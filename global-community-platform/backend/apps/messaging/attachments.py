"""Chat attachments besides photos and voice notes: locations, community events and polls.

Files go through ChatMediaUploadView (kind "file") in media.py; this module holds the rest.

- Location: the coordinates are sent with the message (no map provider, no tracking).
- Community event: only events the sender can see (the same rules as the events API).
- Poll: options are fixed once sent; members can change their vote, and results are
  visible to everyone in the chat. Vote changes are pushed live to the chat.
"""

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import permissions
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from rest_framework import status

from apps.communities.models import Community, CommunityMembership
from apps.events.models import CommunityEvent

from .media import _member_conversation, deliver, expiry_for
from .models import ChatPoll, ChatPollOption, ChatPollVote, Message
from .serializers import poll_payload

MIN_POLL_OPTIONS, MAX_POLL_OPTIONS = 2, 6
MAX_POLL_QUESTION, MAX_POLL_OPTION = 300, 100


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def visible_events(user):
    """Events the user may share: approved communities they can see (same rules as the events API)."""
    return (
        CommunityEvent.objects.filter(community__approval_status=Community.APPROVED)
        .filter(
            Q(community__visibility__in=[Community.PUBLIC, Community.RESTRICTED])
            | Q(community__memberships__user=user, community__memberships__status=CommunityMembership.ACTIVE)
        )
        .distinct()
    )


def broadcast_chat_event(conversation_id, data):
    channel_layer = get_channel_layer()
    if channel_layer is None:
        return
    async_to_sync(channel_layer.group_send)(
        f"chat_{conversation_id}",
        {"type": "chat.event", "data": data},
    )


class LocationView(APIView):
    """POST /conversations/<id>/location/ {latitude, longitude}"""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk):
        conversation = _member_conversation(request, pk)
        try:
            latitude = float(request.data.get("latitude"))
            longitude = float(request.data.get("longitude"))
        except (TypeError, ValueError):
            raise ValidationError({"location": "Send a valid latitude and longitude."})
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValidationError({"location": "Those coordinates are out of range."})
        message = Message.objects.create(
            conversation=conversation, sender=request.user, kind=Message.LOCATION,
            latitude=latitude, longitude=longitude, expires_at=expiry_for(conversation),
        )
        _, data = deliver(message)
        return Response(data, status=status.HTTP_201_CREATED)


class ShareEventView(APIView):
    """POST /conversations/<id>/share-event/ {event_id, caption}"""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk):
        conversation = _member_conversation(request, pk)
        event_id = _to_int(request.data.get("event_id"))
        event = visible_events(request.user).filter(pk=event_id).select_related("community").first() if event_id else None
        if event is None:
            raise ValidationError({"event_id": "That event isn't available."})
        message = Message.objects.create(
            conversation=conversation, sender=request.user, kind=Message.EVENT,
            body=str(request.data.get("caption", "")).strip()[:1000], shared_event=event,
            expires_at=expiry_for(conversation),
        )
        _, data = deliver(message)
        return Response(data, status=status.HTTP_201_CREATED)


class PollCreateView(APIView):
    """POST /conversations/<id>/poll/ {question, options: [...], allows_multiple}"""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk):
        conversation = _member_conversation(request, pk)
        question = str(request.data.get("question", "")).strip()
        if not question or len(question) > MAX_POLL_QUESTION:
            raise ValidationError({"question": f"Write a question of up to {MAX_POLL_QUESTION} characters."})
        raw_options = request.data.get("options", [])
        if not isinstance(raw_options, list):
            raise ValidationError({"options": "Provide the options as a list."})
        options = [str(option).strip() for option in raw_options if str(option).strip()]
        if not MIN_POLL_OPTIONS <= len(options) <= MAX_POLL_OPTIONS:
            raise ValidationError({"options": f"A poll needs {MIN_POLL_OPTIONS} to {MAX_POLL_OPTIONS} options."})
        if any(len(option) > MAX_POLL_OPTION for option in options):
            raise ValidationError({"options": f"Each option can be {MAX_POLL_OPTION} characters at most."})
        if len({option.casefold() for option in options}) != len(options):
            raise ValidationError({"options": "Each option must be different."})
        allows_multiple = str(request.data.get("allows_multiple", "")).lower() in ("1", "true", "yes", "on")

        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation, sender=request.user, kind=Message.POLL, expires_at=expiry_for(conversation),
            )
            poll = ChatPoll.objects.create(message=message, question=question, allows_multiple=allows_multiple)
            ChatPollOption.objects.bulk_create(
                [ChatPollOption(poll=poll, text=text, position=index) for index, text in enumerate(options)]
            )
        _, data = deliver(message)
        return Response(data, status=status.HTTP_201_CREATED)


class PollVoteView(APIView):
    """POST /conversations/<id>/messages/<mid>/poll-vote/ {option_ids: [...]}

    Replaces the viewer's votes on this poll. An empty list takes the vote back.
    """

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk, message_id):
        conversation = _member_conversation(request, pk)
        message = get_object_or_404(Message, pk=message_id, conversation=conversation, kind=Message.POLL, deleted_at__isnull=True)
        try:
            poll = ChatPoll.objects.get(message=message)
        except ChatPoll.DoesNotExist:
            raise ValidationError({"detail": "This poll is no longer available."})

        raw_ids = request.data.get("option_ids", [])
        if not isinstance(raw_ids, list):
            raise ValidationError({"option_ids": "Provide the option IDs as a list."})
        chosen = {_to_int(value) for value in raw_ids}
        if None in chosen:
            raise ValidationError({"option_ids": "Every option ID must be a number."})
        valid = set(poll.options.filter(pk__in=chosen).values_list("pk", flat=True))
        if valid != chosen:
            raise ValidationError({"option_ids": "One or more options don't belong to this poll."})
        if len(chosen) > 1 and not poll.allows_multiple:
            raise ValidationError({"option_ids": "Choose one option."})

        with transaction.atomic():
            ChatPollVote.objects.filter(option__poll=poll, user=request.user).exclude(option_id__in=chosen).delete()
            already = set(ChatPollVote.objects.filter(option__poll=poll, user=request.user).values_list("option_id", flat=True))
            ChatPollVote.objects.bulk_create([ChatPollVote(option_id=option_id, user=request.user) for option_id in chosen - already])

        # Everyone in the chat sees the new counts; "mine" is per viewer, so it is not broadcast.
        broadcast_chat_event(conversation.id, {"type": "poll.updated", "message_id": message.id, "poll": poll_payload(message)})
        return Response(poll_payload(message, request.user.id))
