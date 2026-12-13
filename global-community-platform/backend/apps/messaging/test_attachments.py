"""Files, locations, shared community events and polls in chat."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient, APITestCase

from apps.communities.models import Community, CommunityMembership
from apps.events.models import CommunityEvent
from apps.common.scanning import EICAR

from . import media
from .models import ChatPoll, Message
from .services import get_or_create_direct_conversation

User = get_user_model()


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class ChatAttachmentTests(APITestCase):
    def setUp(self):
        self.amina = User.objects.create_user("amina_a", password="x")
        self.juma = User.objects.create_user("juma_a", password="x")
        self.eve = User.objects.create_user("eve_a", password="x")
        self.chat = get_or_create_direct_conversation(self.amina, self.juma)
        self.amina_client = client_for(self.amina)
        self.juma_client = client_for(self.juma)
        self.eve_client = client_for(self.eve)
        self.url = f"/api/v1/conversations/{self.chat.pk}"

    # ----------------------------------------------------------------- files
    def test_file_is_stored_with_a_safe_name_and_downloads_as_an_attachment(self):
        upload = SimpleUploadedFile("../My report (final).txt", b"hello world", content_type="text/plain")
        response = self.amina_client.post(f"{self.url}/media/", {"kind": "file", "file": upload}, format="multipart")

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["kind"], "file")
        self.assertEqual(response.data["file_name"], "My report _final_.txt")

        download = self.juma_client.get(response.data["media_url"])
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"hello world")
        self.assertTrue(download["Content-Disposition"].startswith("attachment; filename="))
        self.assertEqual(download["X-Content-Type-Options"], "nosniff")

    def test_programs_and_web_pages_are_refused(self):
        for name in ["setup.exe", "page.html", "script.js"]:
            with self.subTest(name=name):
                upload = SimpleUploadedFile(name, b"data")
                response = self.amina_client.post(f"{self.url}/media/", {"kind": "file", "file": upload}, format="multipart")
                self.assertEqual(response.status_code, 400)

    def test_eicar_test_file_is_refused(self):
        upload = SimpleUploadedFile("notes.txt", EICAR, content_type="text/plain")
        response = self.amina_client.post(f"{self.url}/media/", {"kind": "file", "file": upload}, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.filter(kind="file").exists())

    def test_file_size_limit(self):
        upload = SimpleUploadedFile("big.txt", b"x" * 11)
        with mock.patch.object(media, "MAX_CHAT_FILE_BYTES", 10):
            response = self.amina_client.post(f"{self.url}/media/", {"kind": "file", "file": upload}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_file_cannot_be_sent_with_a_claimed_upload_key(self):
        response = self.amina_client.post(f"{self.url}/media/", {"kind": "file", "file_key": "abc"}, format="json")
        self.assertEqual(response.status_code, 400)

    # -------------------------------------------------------------- location
    def test_location_is_sent_and_validated(self):
        response = self.amina_client.post(f"{self.url}/location/", {"latitude": -6.8, "longitude": 39.28}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["kind"], "location")
        self.assertAlmostEqual(response.data["latitude"], -6.8)
        self.assertAlmostEqual(response.data["longitude"], 39.28)

        bad = self.amina_client.post(f"{self.url}/location/", {"latitude": 123, "longitude": 0}, format="json")
        self.assertEqual(bad.status_code, 400)
        nan = self.amina_client.post(f"{self.url}/location/", {"latitude": "nan", "longitude": 0}, format="json")
        self.assertEqual(nan.status_code, 400)

    def test_non_member_cannot_share_location(self):
        response = self.eve_client.post(f"{self.url}/location/", {"latitude": 1, "longitude": 1}, format="json")
        self.assertEqual(response.status_code, 403)

    # ---------------------------------------------------------------- events
    def _event(self, visibility, owner, title):
        community = Community.objects.create(
            name=title, description="d", created_by=owner, visibility=visibility, approval_status=Community.APPROVED,
        )
        CommunityMembership.objects.create(community=community, user=owner, role=CommunityMembership.OWNER,
                                           status=CommunityMembership.ACTIVE)
        return CommunityEvent.objects.create(
            community=community, created_by=owner, title=f"{title} meetup", description="d",
            starts_at="2030-01-01T10:00:00Z", ends_at="2030-01-01T11:00:00Z",
        )

    def test_member_can_share_a_visible_event(self):
        event = self._event(Community.PUBLIC, self.juma, "Open")
        response = self.amina_client.post(f"{self.url}/share-event/", {"event_id": event.pk, "caption": "Come!"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["kind"], "event")
        self.assertEqual(response.data["shared_event"]["title"], "Open meetup")
        self.assertEqual(response.data["shared_event"]["community"], "Open")

    def test_private_community_event_cannot_be_shared_by_outsiders(self):
        event = self._event(Community.PRIVATE, self.juma, "Secret")
        response = self.amina_client.post(f"{self.url}/share-event/", {"event_id": event.pk}, format="json")
        self.assertEqual(response.status_code, 400)
        response = self.amina_client.post(f"{self.url}/share-event/", {"event_id": "not-a-number"}, format="json")
        self.assertEqual(response.status_code, 400)

    # ----------------------------------------------------------------- polls
    def _create_poll(self, client, options, allows_multiple=False):
        response = client.post(f"{self.url}/poll/", {
            "question": "Where shall we meet?", "options": options, "allows_multiple": allows_multiple,
        }, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.data

    def _vote(self, client, message_id, option_ids):
        return client.post(f"{self.url}/messages/{message_id}/poll-vote/", {"option_ids": option_ids}, format="json")

    def test_poll_votes_can_be_changed_and_are_counted(self):
        poll = self._create_poll(self.amina_client, ["Town", "Beach", "Online"])
        self.assertEqual(poll["kind"], "poll")
        town, beach, _ = [option["id"] for option in poll["poll"]["options"]]

        first = self._vote(self.juma_client, poll["id"], [town])
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual({o["id"]: o["votes"] for o in first.data["options"]}[town], 1)

        changed = self._vote(self.juma_client, poll["id"], [beach])
        counts = {o["id"]: o["votes"] for o in changed.data["options"]}
        self.assertEqual((counts[town], counts[beach]), (0, 1))

        history = self.amina_client.get(f"{self.url}/messages/").json()
        shown = next(m for m in history if m["id"] == poll["id"])["poll"]
        self.assertEqual({o["id"]: o["votes"] for o in shown["options"]}[beach], 1)
        self.assertFalse(any(o["mine"] for o in shown["options"]), "amina has not voted")

        retracted = self._vote(self.juma_client, poll["id"], [])
        self.assertEqual(sum(o["votes"] for o in retracted.data["options"]), 0)

    def test_single_choice_poll_refuses_two_options(self):
        poll = self._create_poll(self.amina_client, ["A", "B"])
        a, b = [o["id"] for o in poll["poll"]["options"]]
        response = self._vote(self.juma_client, poll["id"], [a, b])
        self.assertEqual(response.status_code, 400)

    def test_multiple_choice_poll_accepts_several_options(self):
        poll = self._create_poll(self.amina_client, ["A", "B", "C"], allows_multiple=True)
        a, _, c = [o["id"] for o in poll["poll"]["options"]]
        response = self._vote(self.juma_client, poll["id"], [a, c])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(o["id"] for o in response.data["options"] if o["votes"]), sorted([a, c]))

    def test_poll_option_rules(self):
        for options in (["only one"], ["same", "Same"], ["short", "x" * 101]):
            with self.subTest(options=options):
                response = self.amina_client.post(f"{self.url}/poll/", {"question": "Q?", "options": options}, format="json")
                self.assertEqual(response.status_code, 400)
        response = self.amina_client.post(f"{self.url}/poll/", {"question": "", "options": ["a", "b"]}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_vote_for_option_of_another_poll_is_refused(self):
        first = self._create_poll(self.amina_client, ["A", "B"])
        second = self._create_poll(self.amina_client, ["C", "D"])
        foreign = second["poll"]["options"][0]["id"]
        response = self._vote(self.juma_client, first["id"], [foreign])
        self.assertEqual(response.status_code, 400)

    def test_non_member_cannot_vote_or_create_polls(self):
        poll = self._create_poll(self.amina_client, ["A", "B"])
        self.assertEqual(self._vote(self.eve_client, poll["id"], [poll["poll"]["options"][0]["id"]]).status_code, 403)
        self.assertEqual(
            self.eve_client.post(f"{self.url}/poll/", {"question": "Q", "options": ["a", "b"]}, format="json").status_code,
            403,
        )
        self.assertTrue(ChatPoll.objects.filter(pk=poll["poll"]["id"]).exists())
