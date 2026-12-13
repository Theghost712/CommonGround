"""End-to-end encryption: device keys, chat key envelopes, encrypted messages and the key backup."""

import base64

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient, APITestCase

from .models import ChatKeyEnvelope, DeviceKey, Message
from .services import get_or_create_direct_conversation

User = get_user_model()


def b64(n):
    return base64.b64encode(bytes(range(256))[:n]).decode()


PUBLIC_KEY = b64(32)
WRAPPED = b64(92)  # ephemeral key (32) + nonce (12) + wrapped chat key (32) + tag (16)


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class EndToEndEncryptionTests(APITestCase):
    def setUp(self):
        self.amina = User.objects.create_user("amina_e", password="x")
        self.juma = User.objects.create_user("juma_e", password="x")
        self.eve = User.objects.create_user("eve_e", password="x")
        self.chat = get_or_create_direct_conversation(self.amina, self.juma)
        self.amina_client = client_for(self.amina)
        self.juma_client = client_for(self.juma)
        self.eve_client = client_for(self.eve)
        self.url = f"/api/v1/conversations/{self.chat.pk}"

    def register(self, client, device_id):
        response = client.put("/api/v1/e2ee/devices/", {"device_id": device_id, "public_key": PUBLIC_KEY}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.data["id"]

    def distribute(self, device_pk, epoch=1):
        return self.amina_client.post(f"{self.url}/keys/", {"envelopes": [{"device_id": device_pk, "epoch": epoch, "wrapped_key": WRAPPED}]}, format="json")

    def test_device_key_must_be_a_32_byte_key(self):
        response = self.amina_client.put("/api/v1/e2ee/devices/", {"device_id": "phone-amina-1", "public_key": b64(10)}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_members_can_see_each_others_devices_but_outsiders_cannot(self):
        self.register(self.amina_client, "phone-amina-1")
        self.register(self.juma_client, "phone-juma-1")
        response = self.juma_client.get(f"{self.url}/devices/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual({d["device_id"] for d in response.data}, {"phone-amina-1", "phone-juma-1"})
        self.assertEqual(self.eve_client.get(f"{self.url}/devices/").status_code, 404)

    def test_envelopes_are_only_stored_for_member_devices(self):
        self.register(self.amina_client, "phone-amina-1")
        juma_device = self.register(self.juma_client, "phone-juma-1")
        eve_device = self.register(self.eve_client, "phone-eve-1")
        self.assertEqual(self.distribute(juma_device).status_code, 201)
        response = self.distribute(eve_device)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ChatKeyEnvelope.objects.filter(conversation=self.chat).count(), 1)

    def test_a_device_reads_only_its_own_envelopes(self):
        self.register(self.amina_client, "phone-amina-1")
        juma_device = self.register(self.juma_client, "phone-juma-1")
        self.distribute(juma_device)
        mine = self.juma_client.get(f"{self.url}/keys/", {"device_id": "phone-juma-1"})
        self.assertEqual(mine.data, {"latest_epoch": 1, "envelopes": [{"epoch": 1, "wrapped_key": WRAPPED}]})
        other = self.amina_client.get(f"{self.url}/keys/", {"device_id": "phone-juma-1"})
        self.assertEqual(other.data, {"latest_epoch": 1, "envelopes": []})

    def test_encrypted_text_needs_a_distributed_key(self):
        self.register(self.amina_client, "phone-amina-1")
        response = self.amina_client.post(f"{self.url}/messages/", {"encrypted": True, "ciphertext": WRAPPED, "key_epoch": 1}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_encrypted_message_is_stored_as_ciphertext_and_hidden_from_previews(self):
        self.register(self.amina_client, "phone-amina-1")
        juma_device = self.register(self.juma_client, "phone-juma-1")
        self.distribute(juma_device)
        response = self.amina_client.post(
            f"{self.url}/messages/", {"encrypted": True, "ciphertext": WRAPPED, "key_epoch": 1, "body": ""}, format="json"
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["preview"], "🔒 Encrypted message")
        self.assertEqual(response.data["body"], "")
        stored = Message.objects.get(pk=response.data["id"])
        self.assertTrue(stored.encrypted)
        self.assertEqual(stored.ciphertext, WRAPPED)
        self.assertEqual(stored.body, "")

        listed = self.juma_client.get(f"{self.url}/messages/").data
        self.assertEqual(listed[-1]["ciphertext"], WRAPPED)
        self.assertEqual(listed[-1]["key_epoch"], 1)

    def test_encrypted_messages_cannot_carry_plain_text(self):
        self.register(self.amina_client, "phone-amina-1")
        juma_device = self.register(self.juma_client, "phone-juma-1")
        self.distribute(juma_device)
        response = self.amina_client.post(
            f"{self.url}/messages/", {"encrypted": True, "ciphertext": WRAPPED, "key_epoch": 1, "body": "hello"}, format="json"
        )
        self.assertEqual(response.status_code, 400)

    def test_plain_messages_still_work(self):
        response = self.amina_client.post(f"{self.url}/messages/", {"body": "hi"}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.data["encrypted"])
        self.assertEqual(response.data["body"], "hi")

    def test_key_backup_round_trip_and_validation(self):
        salt = b64(16)
        self.assertEqual(self.amina_client.get("/api/v1/e2ee/backup/").status_code, 404)
        response = self.amina_client.put(
            "/api/v1/e2ee/backup/", {"salt": salt, "iterations": 600000, "blob": b64(64)}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        got = self.amina_client.get("/api/v1/e2ee/backup/")
        self.assertEqual(got.data["salt"], salt)
        self.assertEqual(got.data["iterations"], 600000)
        bad = self.amina_client.put("/api/v1/e2ee/backup/", {"salt": salt, "iterations": 5, "blob": b64(64)}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.juma_client.get("/api/v1/e2ee/backup/").status_code, 404)


class EncryptedMediaTests(APITestCase):
    """Encrypted photos, voice notes and files: stored as sealed bytes, no server processing."""

    def setUp(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.SimpleUploadedFile = SimpleUploadedFile
        self.amina = User.objects.create_user("amina_m", password="x")
        self.juma = User.objects.create_user("juma_m", password="x")
        self.eve = User.objects.create_user("eve_m", password="x")
        self.chat = get_or_create_direct_conversation(self.amina, self.juma)
        self.amina_client = client_for(self.amina)
        self.juma_client = client_for(self.juma)
        self.eve_client = client_for(self.eve)
        self.url = f"/api/v1/conversations/{self.chat.pk}"
        amina_device = self._register(self.amina_client, "phone-amina-m")
        juma_device = self._register(self.juma_client, "phone-juma-m")
        self.amina_client.post(f"{self.url}/keys/", {"envelopes": [
            {"device_id": amina_device, "epoch": 1, "wrapped_key": WRAPPED},
            {"device_id": juma_device, "epoch": 1, "wrapped_key": WRAPPED},
        ]}, format="json")

    def _register(self, client, device_id):
        return client.put("/api/v1/e2ee/devices/", {"device_id": device_id, "public_key": PUBLIC_KEY}, format="json").data["id"]

    def upload(self, client, kind, payload=b"sealed-bytes-\x00\x01\x02", name="blob.bin", epoch="1", ciphertext="c2VhbGVkLW1ldGE="):
        file = self.SimpleUploadedFile(name, payload, content_type="application/octet-stream")
        return client.post(f"{self.url}/media/", {"kind": kind, "file": file, "encrypted": "true",
                                                 "key_epoch": epoch, "ciphertext": ciphertext}, format="multipart")

    def test_encrypted_photo_is_stored_as_is_and_downloads_as_ciphertext(self):
        response = self.upload(self.amina_client, "photo", payload=b"\x89sealed-photo")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.data["encrypted"])
        self.assertEqual(response.data["thumb_url"], "")
        self.assertEqual(response.data["processing"], "")
        message = Message.objects.get(pk=response.data["id"])
        self.assertEqual(message.thumbnail.name, "")
        self.assertEqual(message.file_name, "")
        self.assertEqual(message.body, "")
        self.assertTrue(message.media.name.endswith(".bin"))
        download = self.juma_client.get(response.data["media_url"])
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"\x89sealed-photo")

    def test_encrypted_voice_note_is_accepted(self):
        response = self.upload(self.amina_client, "voice", payload=b"opaque-audio")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["kind"], "voice")

    def test_encrypted_upload_needs_a_distributed_key(self):
        response = self.upload(self.amina_client, "photo", epoch="9")
        self.assertEqual(response.status_code, 400)

    def test_encrypted_upload_needs_a_file_and_ciphertext(self):
        response = self.amina_client.post(f"{self.url}/media/", {"kind": "photo", "encrypted": "true", "key_epoch": "1", "ciphertext": "x"}, format="multipart")
        self.assertEqual(response.status_code, 400)
        response = self.amina_client.post(f"{self.url}/media/", {"kind": "photo", "encrypted": "true", "key_epoch": "1",
                                                               "file": self.SimpleUploadedFile("b.bin", b"x")}, format="multipart")
        self.assertEqual(response.status_code, 400)

    def test_non_members_cannot_upload(self):
        response = self.upload(self.eve_client, "photo")
        self.assertEqual(response.status_code, 403)

    def test_encrypted_location_message_has_no_coordinates_on_the_server(self):
        response = self.amina_client.post(f"{self.url}/messages/", {"kind": "location", "encrypted": True,
                                                                   "ciphertext": WRAPPED, "key_epoch": 1}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data["kind"], "location")
        self.assertIsNone(response.data["latitude"])
        self.assertIsNone(response.data["poll"])

    def test_encrypted_messages_cannot_use_file_kind(self):
        response = self.amina_client.post(f"{self.url}/messages/", {"kind": "file", "encrypted": True,
                                                                   "ciphertext": WRAPPED, "key_epoch": 1}, format="json")
        self.assertEqual(response.status_code, 400)
