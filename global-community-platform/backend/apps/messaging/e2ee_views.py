"""Key directory and key exchange for end-to-end encryption.

The server stores public keys, wrapped chat keys and an encrypted key backup. It never sees a
private key or a plain chat key, so it cannot read encrypted messages.
"""

import base64
import binascii
import re

from django.db import transaction
from rest_framework import permissions, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import ChatKeyEnvelope, Conversation, ConversationMember, DeviceKey, KeyBackup

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_WRAPPED_KEY = 512
MAX_BACKUP_BLOB = 20000
MIN_ITERATIONS, MAX_ITERATIONS = 100_000, 2_000_000


def _decoded_length(value):
    try:
        return len(base64.b64decode(value, validate=True))
    except (binascii.Error, ValueError, TypeError):
        return -1


def _member_conversation(request, pk):
    """The conversation, if the requester is an active member. Anyone else gets 404."""
    conversation = Conversation.objects.filter(pk=pk).first()
    if conversation is None or not ConversationMember.objects.filter(
        conversation=conversation, user=request.user, is_active=True
    ).exists():
        raise NotFound()
    return conversation


class DeviceKeyView(APIView):
    """GET: my registered devices. PUT: register or refresh this device's public key."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        devices = DeviceKey.objects.filter(user=request.user).values("id", "device_id", "public_key")
        return Response(list(devices))

    def put(self, request):
        device_id = str(request.data.get("device_id", "")).strip()
        public_key = str(request.data.get("public_key", "")).strip()
        if not DEVICE_ID_RE.match(device_id):
            raise ValidationError({"device_id": "Invalid device id."})
        if _decoded_length(public_key) != 32:
            raise ValidationError({"public_key": "Expected a base64 X25519 public key (32 bytes)."})
        device, _ = DeviceKey.objects.update_or_create(
            user=request.user, device_id=device_id, defaults={"public_key": public_key}
        )
        return Response({"id": device.id, "device_id": device.device_id, "public_key": device.public_key})


class ConversationDevicesView(APIView):
    """The public keys of every active member's devices, so the chat key can be wrapped for each one."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        conversation = _member_conversation(request, pk)
        member_ids = ConversationMember.objects.filter(conversation=conversation, is_active=True).values_list("user_id", flat=True)
        devices = DeviceKey.objects.filter(user_id__in=member_ids).values("id", "user_id", "device_id", "public_key")
        return Response(list(devices))


class ConversationKeysView(APIView):
    """GET: my wrapped chat keys for one device, and the latest epoch. POST: store wrapped chat keys for members' devices."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        conversation = _member_conversation(request, pk)
        device_id = str(request.query_params.get("device_id", "")).strip()
        envelopes = ChatKeyEnvelope.objects.filter(
            conversation=conversation, device__user=request.user, device__device_id=device_id
        ).values("epoch", "wrapped_key")
        # latest_epoch tells a device whether the chat already has a key, so it never creates a second one.
        latest = ChatKeyEnvelope.objects.filter(conversation=conversation).order_by("-epoch").values_list("epoch", flat=True).first()
        return Response({"latest_epoch": latest or 0, "envelopes": list(envelopes)})

    def post(self, request, pk):
        conversation = _member_conversation(request, pk)
        items = request.data.get("envelopes")
        if not isinstance(items, list) or not items or len(items) > 500:
            raise ValidationError({"envelopes": "Send between 1 and 500 envelopes."})

        member_ids = set(ConversationMember.objects.filter(conversation=conversation, is_active=True).values_list("user_id", flat=True))
        devices = {d.id: d for d in DeviceKey.objects.filter(user_id__in=member_ids)}
        rows = []
        for item in items:
            if not isinstance(item, dict):
                raise ValidationError({"envelopes": "Each envelope must be an object."})
            try:
                device = devices[int(item.get("device_id"))]
                epoch = int(item.get("epoch"))
            except (KeyError, TypeError, ValueError):
                raise ValidationError({"envelopes": "Each envelope needs a device of a member and an epoch."})
            wrapped = str(item.get("wrapped_key", "")).strip()
            if epoch < 1 or not wrapped or len(wrapped) > MAX_WRAPPED_KEY or _decoded_length(wrapped) < 60:
                raise ValidationError({"envelopes": "Invalid wrapped key."})
            rows.append(ChatKeyEnvelope(conversation=conversation, device=device, epoch=epoch, wrapped_key=wrapped))

        with transaction.atomic():
            ChatKeyEnvelope.objects.bulk_create(rows, ignore_conflicts=True)
        return Response({"stored": len(rows)}, status=status.HTTP_201_CREATED)


class KeyBackupView(APIView):
    """GET / PUT: my encrypted key backup. The server stores the blob and cannot open it."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        backup = KeyBackup.objects.filter(user=request.user).first()
        if backup is None:
            raise NotFound()
        return Response({"salt": backup.salt, "iterations": backup.iterations, "blob": backup.blob,
                         "updated_at": backup.updated_at})

    def put(self, request):
        salt = str(request.data.get("salt", "")).strip()
        blob = str(request.data.get("blob", "")).strip()
        try:
            iterations = int(request.data.get("iterations"))
        except (TypeError, ValueError):
            raise ValidationError({"iterations": "Invalid iteration count."})
        if _decoded_length(salt) < 16:
            raise ValidationError({"salt": "Salt must be at least 16 bytes, base64."})
        if not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
            raise ValidationError({"iterations": "Iteration count is out of range."})
        if not blob or len(blob) > MAX_BACKUP_BLOB or _decoded_length(blob) < 29:
            raise ValidationError({"blob": "Invalid backup."})
        KeyBackup.objects.update_or_create(
            user=request.user, defaults={"salt": salt, "iterations": iterations, "blob": blob}
        )
        return Response({"detail": "Key backup saved."})
