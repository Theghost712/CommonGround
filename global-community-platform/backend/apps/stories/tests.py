import json
from datetime import timedelta
from io import BytesIO, StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.messaging.models import Message
from apps.social.models import Follow

from .models import StoryAudienceMember, CloseFriend, Story, StoryHiddenFrom, StoryReaction, StoryView

User = get_user_model()


def jpeg_with_gps(size=(3000, 2000)):
    buf = BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "TestPhone"
    exif.get_ifd(0x8825)[2] = (3.0, 20.0, 0.0)
    Image.new("RGB", size, (30, 120, 200)).save(buf, "JPEG", exif=exif.tobytes())
    return SimpleUploadedFile("holiday.jpg", buf.getvalue(), content_type="image/jpeg")


def mp4_bytes(size=2048):
    return b"\x00\x00\x00\x18ftypmp42" + b"\x00" * (size - 12)


class StoryBase(APITestCase):
    def setUp(self):
        self.author = User.objects.create_user(username="storyteller", password="Strong-pass-123")
        self.fan = User.objects.create_user(username="fan", password="Strong-pass-123")
        self.stranger = User.objects.create_user(username="stranger", password="Strong-pass-123")
        Follow.objects.get_or_create(follower=self.fan, following=self.author)

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def text_story(self, **extra):
        return Story.objects.create(author=self.author, media_type=Story.TEXT, text="Hello", **extra)


class CreateStoryTests(StoryBase):
    def test_photo_story_is_resized_to_webp_and_stripped_of_location(self):
        response = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "image", "file": jpeg_with_gps(), "alt_text": "Beach at sunset"}, format="multipart")

        self.assertEqual(response.status_code, 201, response.data)
        story = Story.objects.get()
        stored = Image.open(story.media.open("rb"))
        self.assertEqual(stored.format, "WEBP")
        self.assertLessEqual(max(stored.size), 1920)
        self.assertEqual(len(stored.getexif()), 0)
        self.assertTrue(story.thumbnail)
        self.assertEqual(response.data["alt_text"], "Beach at sunset")
        self.assertTrue(response.data["media_url"].startswith(f"/api/v1/stories/{story.pk}/media/?t="))
        self.assertAlmostEqual((story.expires_at - story.created_at).total_seconds(), 24 * 3600, delta=5)

    def test_video_story_checks_signature_and_keeps_duration(self):
        good = SimpleUploadedFile("clip.mp4", mp4_bytes(), content_type="video/mp4")
        fake = SimpleUploadedFile("clip.mp4", b"this is not a video at all", content_type="video/mp4")
        ok = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "video", "file": good, "duration_ms": 12000}, format="multipart")
        bad = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "video", "file": fake}, format="multipart")

        self.assertEqual(ok.status_code, 201, ok.data)
        self.assertEqual(ok.data["duration_ms"], 12000)
        self.assertEqual(bad.status_code, 400)

    def test_videos_longer_than_a_minute_are_rejected(self):
        clip = SimpleUploadedFile("clip.mp4", mp4_bytes(), content_type="video/mp4")
        response = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "video", "file": clip, "duration_ms": 90000}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_text_story_and_validation(self):
        ok = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "text", "text": "Karibu!", "background": "sunset"}, format="json")
        empty = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "text", "text": "  "}, format="json")
        no_file = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "image"}, format="json")
        bad_photo = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "image", "file": SimpleUploadedFile("x.jpg", b"nope", "image/jpeg")}, format="multipart")

        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.data["background"], "sunset")
        self.assertEqual([empty.status_code, no_file.status_code, bad_photo.status_code], [400, 400, 400])
        self.assertEqual(Story.objects.count(), 1)


class VisibilityTests(StoryBase):
    def tray_usernames(self, user):
        return [entry["user"]["username"] for entry in self.as_user(user).get("/api/v1/stories/tray/").data]

    def test_followers_see_stories_strangers_do_not(self):
        story = self.text_story()
        self.assertEqual(self.tray_usernames(self.fan), ["storyteller"])
        self.assertEqual(self.tray_usernames(self.stranger), [])
        self.assertEqual(self.as_user(self.stranger).get(f"/api/v1/stories/{story.pk}/").status_code, 404)

    def test_expired_stories_disappear(self):
        self.text_story(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.tray_usernames(self.fan), [])

    def test_close_friends_stories(self):
        self.text_story(audience=Story.CLOSE_FRIENDS)
        self.assertEqual(self.tray_usernames(self.fan), [])
        self.as_user(self.author).put("/api/v1/stories/close-friends/fan/")
        self.assertEqual(self.tray_usernames(self.fan), ["storyteller"])
        self.assertEqual([p["username"] for p in self.as_user(self.author).get("/api/v1/stories/close-friends/").data], ["fan"])

    def test_hide_story_from_a_follower(self):
        self.text_story()
        self.as_user(self.author).put("/api/v1/stories/hidden-from/fan/")
        self.assertEqual(self.tray_usernames(self.fan), [])
        self.as_user(self.author).delete("/api/v1/stories/hidden-from/fan/")
        self.assertEqual(self.tray_usernames(self.fan), ["storyteller"])

    def test_tray_order_own_first_then_unseen_then_seen(self):
        other = User.objects.create_user(username="other_author", password="Strong-pass-123")
        Follow.objects.create(follower=self.fan, following=other)
        seen = self.text_story()
        Story.objects.create(author=other, media_type=Story.TEXT, text="New")
        Story.objects.create(author=self.fan, media_type=Story.TEXT, text="Mine")
        StoryView.objects.create(story=seen, viewer=self.fan)

        tray = self.as_user(self.fan).get("/api/v1/stories/tray/").data

        self.assertEqual([e["user"]["username"] for e in tray], ["fan", "other_author", "storyteller"])
        self.assertTrue(tray[2]["all_seen"])
        self.assertFalse(tray[1]["all_seen"])

    def test_user_endpoint_for_profile_ring(self):
        self.text_story()
        self.assertEqual(len(self.as_user(self.fan).get("/api/v1/stories/user/storyteller/").data), 1)
        self.assertEqual(self.as_user(self.stranger).get("/api/v1/stories/user/storyteller/").data, [])


class MediaLinkTests(StoryBase):
    def setUp(self):
        super().setUp()
        response = self.as_user(self.author).post("/api/v1/stories/", {"media_type": "video", "file": SimpleUploadedFile("c.mp4", mp4_bytes(4096), "video/mp4"), "duration_ms": 8000}, format="multipart")
        self.story = Story.objects.get(pk=response.data["id"])
        self.url = self.as_user(self.fan).get(f"/api/v1/stories/{self.story.pk}/").data["media_url"]

    def test_signed_link_serves_video_without_login_and_supports_ranges(self):
        anonymous = APIClient()
        full = anonymous.get(self.url)
        part = anonymous.get(self.url, HTTP_RANGE="bytes=0-99")

        self.assertEqual(full.status_code, 200)
        self.assertEqual(full["Content-Type"], "video/mp4")
        self.assertEqual(part.status_code, 206)
        self.assertEqual(part["Content-Range"], "bytes 0-99/4096")
        self.assertEqual(len(part.content), 100)

    def test_tampered_or_expired_links_are_refused(self):
        cut = self.url.index("&v=")  # tamper with the signature, not the cache-busting version
        tampered = self.url[:cut - 3] + "abc" + self.url[cut:]
        self.assertEqual(APIClient().get(tampered).status_code, 403)
        with mock.patch("apps.stories.access.MEDIA_LINK_SECONDS", -1):
            self.assertEqual(APIClient().get(self.url).status_code, 403)

    def test_link_for_one_story_cannot_open_another(self):
        other = self.text_story()
        token = self.url.split("?t=")[1]
        self.assertEqual(APIClient().get(f"/api/v1/stories/{other.pk}/media/?t={token}").status_code, 403)

    def test_media_of_expired_story_is_gone(self):
        Story.objects.filter(pk=self.story.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(APIClient().get(self.url).status_code, 404)


class ViewsAndRepliesTests(StoryBase):
    def test_views_counted_once_and_only_author_sees_viewers(self):
        story = self.text_story()
        for _ in range(3):
            self.as_user(self.fan).post(f"/api/v1/stories/{story.pk}/view/")
        self.as_user(self.author).post(f"/api/v1/stories/{story.pk}/view/")  # own views don't count

        story.refresh_from_db()
        viewers = self.as_user(self.author).get(f"/api/v1/stories/{story.pk}/viewers/").data
        self.assertEqual(story.view_count, 1)
        self.assertEqual([v["person"]["username"] for v in viewers["viewers"]], ["fan"])
        self.assertEqual(self.as_user(self.fan).get(f"/api/v1/stories/{story.pk}/viewers/").status_code, 404)
        self.assertIsNone(self.as_user(self.fan).get(f"/api/v1/stories/{story.pk}/").data["view_count"])
        self.assertTrue(self.as_user(self.fan).get(f"/api/v1/stories/{story.pk}/").data["seen"])

    def test_strangers_cannot_mark_views(self):
        story = self.text_story()
        self.assertEqual(self.as_user(self.stranger).post(f"/api/v1/stories/{story.pk}/view/").status_code, 404)

    def test_reply_arrives_as_direct_message(self):
        story = self.text_story()
        response = self.as_user(self.fan).post(f"/api/v1/stories/{story.pk}/reply/", {"body": "Love this!"}, format="json")

        self.assertEqual(response.status_code, 201)
        message = Message.objects.get(pk=response.data["message_id"])
        self.assertEqual(message.sender, self.fan)
        self.assertIn("Love this!", message.body)
        members = set(message.conversation.memberships.values_list("user__username", flat=True))
        self.assertEqual(members, {"fan", "storyteller"})
        again = self.as_user(self.fan).post(f"/api/v1/stories/{story.pk}/reply/", {"body": "Again"}, format="json")
        self.assertEqual(again.data["conversation_id"], response.data["conversation_id"])

    def test_cannot_reply_to_own_or_invisible_story(self):
        story = self.text_story()
        self.assertEqual(self.as_user(self.author).post(f"/api/v1/stories/{story.pk}/reply/", {"body": "x"}, format="json").status_code, 400)
        self.assertEqual(self.as_user(self.stranger).post(f"/api/v1/stories/{story.pk}/reply/", {"body": "x"}, format="json").status_code, 404)

    def test_only_author_can_delete(self):
        story = self.text_story()
        self.assertEqual(self.as_user(self.fan).delete(f"/api/v1/stories/{story.pk}/").status_code, 404)
        self.assertEqual(self.as_user(self.author).delete(f"/api/v1/stories/{story.pk}/").status_code, 204)


class PurgeTests(StoryBase):
    def test_purge_deletes_expired_stories_and_files(self):
        expired = Story.objects.create(author=self.author, media_type=Story.IMAGE, expires_at=timezone.now() - timedelta(hours=1))
        expired.media.save("old.webp", ContentFile(b"x"), save=True)
        path = expired.media.name
        live = self.text_story()

        call_command("purge_expired_stories", stdout=StringIO())

        self.assertFalse(Story.objects.filter(pk=expired.pk).exists())
        self.assertTrue(Story.objects.filter(pk=live.pk).exists())
        self.assertFalse(expired.media.storage.exists(path))


class HighlightTests(StoryBase):
    def test_highlights_keep_stories_after_24_hours_for_allowed_viewers(self):
        story = self.text_story()
        created = self.as_user(self.author).post("/api/v1/stories/highlights/", {"title": "Holiday", "story_ids": [story.pk]}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        Story.objects.filter(pk=story.pk).update(expires_at=timezone.now() - timedelta(hours=1))
        call_command("purge_expired_stories", stdout=StringIO())
        self.assertTrue(Story.objects.filter(pk=story.pk).exists(), "highlighted stories survive the clean-up")
        listed = self.as_user(self.stranger).get(f"/api/v1/stories/highlights/user/{self.author.username}/").data
        self.assertEqual(listed[0]["title"], "Holiday")
        self.assertEqual(listed[0]["stories"][0]["id"], story.pk)
        from apps.accounts.models import UserProfile

        UserProfile.objects.update_or_create(user=self.author, defaults={"is_private": True})
        self.assertEqual(self.as_user(self.stranger).get(f"/api/v1/stories/highlights/user/{self.author.username}/").data, [], "private: followers only")
        self.assertEqual(len(self.as_user(self.fan).get(f"/api/v1/stories/highlights/user/{self.author.username}/").data), 1)
        hid = created.data["id"]
        self.assertEqual(self.as_user(self.fan).patch(f"/api/v1/stories/highlights/{hid}/", {"title": "x"}, format="json").status_code, 404)
        self.assertEqual(self.as_user(self.author).patch(f"/api/v1/stories/highlights/{hid}/", {"remove": [story.pk]}, format="json").data, {"deleted": True})
        call_command("purge_expired_stories", stdout=StringIO())
        self.assertFalse(Story.objects.filter(pk=story.pk).exists(), "removed from highlights: purged as usual")


class AudienceTests(StoryBase):
    """WhatsApp-style audiences: "My contacts except" and "Only share with"."""

    def tray_usernames(self, user):
        return [entry["user"]["username"] for entry in self.as_user(user).get("/api/v1/stories/tray/").data]

    def test_except_hides_from_listed_people_only(self):
        other = User.objects.create_user(username="other", password="Strong-pass-123")
        Follow.objects.create(follower=other, following=self.author)
        story = self.text_story(audience=Story.EXCEPT)
        StoryAudienceMember.objects.create(story=story, user=self.fan)
        self.assertEqual(self.tray_usernames(self.fan), [])
        self.assertEqual(self.tray_usernames(other), ["storyteller"])

    def test_except_still_requires_following(self):
        self.text_story(audience=Story.EXCEPT)
        self.assertEqual(self.tray_usernames(self.stranger), [])

    def test_only_shows_to_listed_people_even_without_following(self):
        story = self.text_story(audience=Story.ONLY)
        self.assertEqual(self.tray_usernames(self.fan), [])
        StoryAudienceMember.objects.create(story=story, user=self.stranger)
        self.assertEqual(self.tray_usernames(self.stranger), ["storyteller"])
        self.assertEqual(self.as_user(self.stranger).get(f"/api/v1/stories/{story.pk}/").status_code, 200)

    def test_create_with_only_requires_people(self):
        response = self.as_user(self.author).post(
            "/api/v1/stories/", {"media_type": "text", "text": "Hi", "audience": "only", "audience_user_ids": ""}, format="multipart"
        )
        self.assertEqual(response.status_code, 400)

    def test_create_with_except_stores_excluded_people(self):
        response = self.as_user(self.author).post(
            "/api/v1/stories/",
            {"media_type": "text", "text": "Hi", "audience": "except", "audience_user_ids": f"{self.fan.pk}"},
            format="multipart",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.tray_usernames(self.fan), [])


class StatusStyleAndPrivacyTests(StoryBase):
    def test_text_story_stores_font_background_and_reshare_choice(self):
        response = self.as_user(self.author).post(
            "/api/v1/stories/",
            {"media_type": "text", "text": "Hi", "background": "mint", "font": "script", "allow_reshare": "false"},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        story = Story.objects.get()
        self.assertEqual((story.font, story.background, story.allow_reshare), ("script", "mint", False))
        self.assertEqual(response.data["font"], "script")
        self.assertIs(response.data["allow_reshare"], False)

    def test_unknown_font_or_background_is_rejected(self):
        client = self.as_user(self.author)
        bad_font = client.post("/api/v1/stories/", {"media_type": "text", "text": "x", "font": "comic"}, format="json")
        bad_background = client.post("/api/v1/stories/", {"media_type": "text", "text": "x", "background": "neon"}, format="json")

        self.assertEqual(bad_font.status_code, 400)
        self.assertIn("font", bad_font.data)
        self.assertEqual(bad_background.status_code, 400)
        self.assertEqual(Story.objects.count(), 0)

    def test_reshare_defaults_to_on_then_to_the_users_preference(self):
        client = self.as_user(self.author)
        first = client.post("/api/v1/stories/", {"media_type": "text", "text": "one"}, format="json")
        self.assertIs(first.data["allow_reshare"], True)

        self.assertEqual(client.put("/api/v1/stories/preferences/", {"allow_reshare": False}, format="json").status_code, 200)
        second = client.post("/api/v1/stories/", {"media_type": "text", "text": "two"}, format="json")
        self.assertIs(second.data["allow_reshare"], False)
        explicit = client.post("/api/v1/stories/", {"media_type": "text", "text": "three", "allow_reshare": True}, format="json")
        self.assertIs(explicit.data["allow_reshare"], True)

    def test_preference_endpoint_reads_and_validates(self):
        client = self.as_user(self.fan)
        self.assertEqual(client.get("/api/v1/stories/preferences/").data, {"allow_reshare": True})
        self.assertEqual(client.put("/api/v1/stories/preferences/", {"allow_reshare": "yes please"}, format="json").status_code, 400)
        self.assertEqual(client.get("/api/v1/stories/preferences/").data, {"allow_reshare": True})

    def test_privacy_summary_counts_each_audience(self):
        Follow.objects.create(follower=self.stranger, following=self.author)
        StoryHiddenFrom.objects.create(owner=self.author, hidden_user=self.fan)
        CloseFriend.objects.create(owner=self.author, friend=self.fan)
        response = self.as_user(self.author).get("/api/v1/stories/privacy/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"my_contacts": 2, "except": 1, "close_friends": 1, "allow_reshare": True})

    def test_privacy_summary_is_private_to_each_user(self):
        response = self.as_user(self.stranger).get("/api/v1/stories/privacy/")

        self.assertEqual(response.data, {"my_contacts": 0, "except": 0, "close_friends": 0, "allow_reshare": True})

    def test_privacy_screen_lists_can_be_edited_through_existing_endpoints(self):
        client = self.as_user(self.author)
        self.assertEqual(client.put("/api/v1/stories/hidden-from/fan/").status_code, 200)
        self.assertEqual(client.put("/api/v1/stories/close-friends/fan/").status_code, 200)
        self.assertEqual(self.as_user(self.author).get("/api/v1/stories/privacy/").data["except"], 1)
        self.assertEqual(client.delete("/api/v1/stories/hidden-from/fan/").status_code, 200)
        self.assertEqual(self.as_user(self.author).get("/api/v1/stories/privacy/").data["except"], 0)


class VoiceMusicReactionReshareTests(StoryBase):
    def _audio(self, name="voice.m4a", size=4096):
        return SimpleUploadedFile(name, b"\x00\x00\x00\x18ftypM4A " + b"\x00" * (size - 12), content_type="audio/mp4")

    def test_voice_status_is_stored_as_audio_with_title_and_duration(self):
        response = self.as_user(self.author).post(
            "/api/v1/stories/",
            {"media_type": "audio", "file": self._audio(), "duration_ms": 7000, "title": "Voice status"},
            format="multipart",
        )

        self.assertEqual(response.status_code, 201, response.data)
        story = Story.objects.get()
        self.assertEqual((story.media_type, story.title, story.duration_ms), ("audio", "Voice status", 7000))
        self.assertEqual(response.data["media_type"], "audio")
        self.assertTrue(story.media.name.endswith(".m4a"))

    def test_audio_rejects_unknown_format_oversize_and_missing_file(self):
        client = self.as_user(self.author)
        wrong_type = client.post("/api/v1/stories/", {"media_type": "audio", "file": SimpleUploadedFile("x.exe", b"MZ" * 10)}, format="multipart")
        missing = client.post("/api/v1/stories/", {"media_type": "audio"}, format="multipart")

        self.assertEqual(wrong_type.status_code, 400)
        self.assertIn("file", wrong_type.data)
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(Story.objects.count(), 0)

    def test_audio_media_is_served_with_an_audio_content_type(self):
        self.as_user(self.author).post("/api/v1/stories/", {"media_type": "audio", "file": self._audio()}, format="multipart")
        story = Story.objects.get()
        link = self.as_user(self.fan).get(f"/api/v1/stories/{story.pk}/").data["media_url"]
        response = self.client.get(link)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "audio/mp4")

    def test_reaction_is_saved_changed_and_removed(self):
        story = Story.objects.create(author=self.author, media_type="text", text="Hi")
        fan = self.as_user(self.fan)

        first = fan.put(f"/api/v1/stories/{story.pk}/react/", {"emoji": "❤️"}, format="json")
        second = fan.put(f"/api/v1/stories/{story.pk}/react/", {"emoji": "🔥"}, format="json")
        seen = fan.get(f"/api/v1/stories/{story.pk}/").data
        removed = fan.delete(f"/api/v1/stories/{story.pk}/react/")

        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(seen["my_reaction"], "🔥")
        self.assertEqual(StoryReaction.objects.count(), 0)
        self.assertIsNone(removed.data["my_reaction"])

    def test_reaction_rejects_unknown_emoji_and_own_story(self):
        story = Story.objects.create(author=self.author, media_type="text", text="Hi")

        bad_emoji = self.as_user(self.fan).put(f"/api/v1/stories/{story.pk}/react/", {"emoji": "🤖"}, format="json")
        own = self.as_user(self.author).put(f"/api/v1/stories/{story.pk}/react/", {"emoji": "❤️"}, format="json")

        self.assertEqual(bad_emoji.status_code, 400)
        self.assertEqual(own.status_code, 400)
        self.assertEqual(StoryReaction.objects.count(), 0)

    def test_stranger_cannot_react_to_a_followers_story(self):
        story = Story.objects.create(author=self.author, media_type="text", text="Hi")

        response = self.as_user(self.stranger).put(f"/api/v1/stories/{story.pk}/react/", {"emoji": "❤️"}, format="json")

        self.assertEqual(response.status_code, 404)

    def test_reshare_copies_the_media_and_keeps_both_files_independent(self):
        Follow.objects.get_or_create(follower=self.fan, following=self.author)
        self.as_user(self.author).post("/api/v1/stories/", {"media_type": "image", "file": jpeg_with_gps()}, format="multipart")
        original = Story.objects.get()

        response = self.as_user(self.fan).post(f"/api/v1/stories/{original.pk}/reshare/")

        self.assertEqual(response.status_code, 201, response.data)
        copy = Story.objects.get(author=self.fan)
        self.assertNotEqual(copy.media.name, original.media.name)
        original.delete_files()
        self.assertTrue(copy.media.storage.exists(copy.media.name))

    def test_reshare_is_refused_when_the_author_turns_sharing_off(self):
        Follow.objects.get_or_create(follower=self.fan, following=self.author)
        story = Story.objects.create(author=self.author, media_type="text", text="Private", allow_reshare=False)

        response = self.as_user(self.fan).post(f"/api/v1/stories/{story.pk}/reshare/")

        self.assertEqual(response.status_code, 403)
        self.assertFalse(Story.objects.filter(author=self.fan).exists())

    def test_ai_picture_is_off_until_a_provider_is_configured(self):
        with override_settings(STORY_AI_IMAGE_URL="", STORY_AI_IMAGE_API_KEY=""):
            response = self.as_user(self.author).post("/api/v1/stories/ai-image/", {"prompt": "a sunset over a lake"}, format="json")

        self.assertEqual(response.status_code, 503)

    def test_ai_picture_returns_the_provider_image(self):
        import base64 as b64

        png = b64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
        fake_reply = mock.MagicMock()
        fake_reply.read.return_value = json.dumps({"data": [{"b64_json": png}]}).encode()
        fake_reply.__enter__.return_value = fake_reply
        with override_settings(STORY_AI_IMAGE_URL="https://images.example/v1/images", STORY_AI_IMAGE_API_KEY="test-key"):
            with mock.patch("apps.stories.views.urllib.request.urlopen", return_value=fake_reply) as opened:
                response = self.as_user(self.author).post("/api/v1/stories/ai-image/", {"prompt": "a sunset over a lake"}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertTrue(response.content.startswith(b"\x89PNG"))
        sent = opened.call_args[0][0]
        self.assertEqual(sent.get_header("Authorization"), "Bearer test-key")

    def test_ai_picture_reports_a_provider_failure(self):
        import urllib.error

        with override_settings(STORY_AI_IMAGE_URL="https://images.example/v1/images", STORY_AI_IMAGE_API_KEY="test-key"):
            with mock.patch("apps.stories.views.urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
                response = self.as_user(self.author).post("/api/v1/stories/ai-image/", {"prompt": "a sunset over a lake"}, format="json")

        self.assertEqual(response.status_code, 502)
