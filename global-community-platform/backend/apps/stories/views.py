import base64
import json
import os
import urllib.error
import urllib.request
from collections import OrderedDict

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from apps.common import video as video_processing
from apps.common.media import MediaRejected, check_video, process_image, ranged_file_response
from apps.messaging.services import get_or_create_direct_conversation, send_message
from apps.social.serializers import PersonSerializer
from apps.social.services import people_queryset, relationship_map

from .access import can_view, check_media_token, visible_stories
from .models import CloseFriend, Story, StoryHiddenFrom, StoryReaction, StoryView
from .serializers import StoryCreateSerializer, StorySerializer

User = get_user_model()
TRAY_STORY_LIMIT = 500


def _serialize(request, stories, seen_ids=None):
    return StorySerializer(stories, many=True, context={"request": request, "seen_ids": seen_ids or set()}).data


class StoryTrayView(APIView):
    """GET /stories/tray/ — people with active stories, own first, then unseen, then seen."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        me = request.user
        from apps.safety.services import muted_story_authors

        stories = list(visible_stories(me).exclude(author_id__in=muted_story_authors(me)).select_related("author").order_by("author_id", "created_at")[:TRAY_STORY_LIMIT])
        seen_ids = set(StoryView.objects.filter(viewer=me, story_id__in=[s.pk for s in stories]).values_list("story_id", flat=True))
        grouped = OrderedDict()
        for story in stories:
            grouped.setdefault(story.author_id, []).append(story)
        people = {u.pk: u for u in people_queryset().filter(pk__in=grouped.keys())}
        relations = relationship_map(me, grouped.keys())
        entries = []
        for author_id, items in grouped.items():
            if author_id not in people:
                continue
            all_seen = author_id == me.pk or all(s.pk in seen_ids for s in items)
            entries.append({
                "user": PersonSerializer(people[author_id], context={"relations": relations}).data,
                "stories": _serialize(request, items, seen_ids),
                "all_seen": all_seen,
                "latest_at": items[-1].created_at,
                "_own": author_id == me.pk,
            })
        entries.sort(key=lambda e: (not e["_own"], e["all_seen"], -e["latest_at"].timestamp()))
        for entry in entries:
            entry.pop("_own")
        return Response(entries)


def _reshare_default(user, requested):
    """An explicit choice wins; otherwise the user's privacy default (on if they never set one)."""
    if requested is not None:
        return requested
    from .models import StoryPreference

    preference = StoryPreference.objects.filter(user=user).first()
    return preference.allow_reshare if preference else True


class StoryPreferenceView(APIView):
    """GET/PUT /stories/preferences/ — the Status privacy defaults."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response({"allow_reshare": _reshare_default(request.user, None)})

    def put(self, request):
        from .models import StoryPreference

        value = request.data.get("allow_reshare")
        if not isinstance(value, bool):
            raise ValidationError({"allow_reshare": "Send true or false."})
        StoryPreference.objects.update_or_create(user=request.user, defaults={"allow_reshare": value})
        return Response({"allow_reshare": value})


class StoryPrivacySummaryView(APIView):
    """GET /stories/privacy/ — how many people each audience reaches, for the privacy screen."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from apps.social.models import Follow

        from .models import CloseFriend, StoryHiddenFrom

        return Response({
            "my_contacts": Follow.objects.filter(following=request.user).count(),
            "except": StoryHiddenFrom.objects.filter(owner=request.user).count(),
            "close_friends": CloseFriend.objects.filter(owner=request.user).count(),
            "allow_reshare": _reshare_default(request.user, None),
        })


AUDIO_CONTENT_TYPES = {
    "m4a": "audio/mp4", "aac": "audio/aac", "mp3": "audio/mpeg", "ogg": "audio/ogg",
    "webm": "audio/webm", "wav": "audio/wav", "3gp": "audio/3gpp",
}
AUDIO_MAX_BYTES = 12 * 1024 * 1024
REACTIONS = ["❤️", "😂", "😮", "😢", "👏", "🔥"]


def check_audio(uploaded):
    """Accept only known audio formats within the size limit; returns the extension."""
    if uploaded.size > AUDIO_MAX_BYTES:
        raise MediaRejected("Audio must be 12 MB or smaller. Choose a shorter clip.")
    name = uploaded.name or ""
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension not in AUDIO_CONTENT_TYPES:
        raise MediaRejected("Use an audio file: m4a, aac, mp3, ogg, webm, wav or 3gp.")
    return extension


class StoryCreateView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "uploads"

    def post(self, request):
        serializer = StoryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        story = Story(
            author=request.user, media_type=data["media_type"], text=data["text"].strip(),
            background=data["background"], alt_text=data["alt_text"].strip(), audience=data["audience"], title=data["title"].strip(),
            font=data["font"], allow_reshare=_reshare_default(request.user, data["allow_reshare"]),
        )
        claimed = None
        if data.get("file_key") and not data.get("file") and story.media_type in (Story.IMAGE, Story.VIDEO):
            from apps.common.uploads import claim_upload

            purpose = "story-photo" if story.media_type == Story.IMAGE else "story-video"
            claimed = claim_upload(request.user, data["file_key"], purpose)
            data["file"] = claimed.download() if story.media_type == Story.IMAGE else claimed
        try:
            if story.media_type == Story.IMAGE:
                full, thumb, _ = process_image(data["file"])
                story.media.save(full.name, full, save=False)
                story.thumbnail.save(thumb.name, thumb, save=False)
                story.duration_ms = 5000
            elif story.media_type == Story.VIDEO:
                if claimed is not None:
                    extension = check_video(claimed, claimed.size)
                    claimed.move_to(story.media, f"clip.{extension}")
                else:
                    extension = check_video(data["file"])
                    data["file"].name = f"clip.{extension}"
                    story.media.save(data["file"].name, data["file"], save=False)
                story.duration_ms = data["duration_ms"]
                story.processing = video_processing.initial_status()
                if data.get("thumbnail"):
                    _, thumb, _ = process_image(data["thumbnail"])  # poster frame captured by the browser
                    story.thumbnail.save(thumb.name, thumb, save=False)
            elif story.media_type == Story.AUDIO:
                extension = check_audio(data["file"])
                data["file"].name = f"voice.{extension}"
                story.media.save(data["file"].name, data["file"], save=False)
                story.duration_ms = data["duration_ms"]
            else:
                story.duration_ms = min(15000, max(5000, len(story.text) * 60))
            story.save()
            video_processing.schedule(story)
        except MediaRejected as error:
            story.delete_files()
            if claimed is not None:
                claimed.discard()
            raise ValidationError({"file": str(error)})
        if claimed is not None and story.media_type == Story.IMAGE:
            claimed.discard()  # the processed copy is stored; drop the original
        if data["audience_user_ids"]:
            from .models import StoryAudienceMember

            users = User.objects.filter(pk__in=data["audience_user_ids"], is_active=True).exclude(pk=request.user.pk)
            StoryAudienceMember.objects.bulk_create(
                [StoryAudienceMember(story=story, user=user) for user in users], ignore_conflicts=True
            )
        return Response(_serialize(request, [story])[0], status=status.HTTP_201_CREATED)


class StoryReactionView(APIView):
    """PUT /stories/<id>/react/ sets your reaction; DELETE removes it."""

    permission_classes = [permissions.IsAuthenticated]

    def _story(self, request, pk):
        story = get_object_or_404(Story.objects.select_related("author"), pk=pk)
        if not can_view(request.user, story):
            raise Http404
        from apps.safety.services import is_blocked_between

        if is_blocked_between(request.user, story.author):
            raise Http404
        return story

    def put(self, request, pk):
        story = self._story(request, pk)
        if story.author_id == request.user.pk:
            raise ValidationError({"emoji": "You can't react to your own status."})
        emoji = str(request.data.get("emoji", "")).strip()
        if emoji not in REACTIONS:
            raise ValidationError({"emoji": "Choose one of the reactions."})
        StoryReaction.objects.update_or_create(story=story, user=request.user, defaults={"emoji": emoji})
        return Response({"my_reaction": emoji})

    def delete(self, request, pk):
        story = self._story(request, pk)
        StoryReaction.objects.filter(story=story, user=request.user).delete()
        return Response({"my_reaction": None})


class StoryReshareView(APIView):
    """POST /stories/<id>/reshare/ — share someone's status to your own contacts.

    The media is copied into a new file, so deleting either status never removes the other's file."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle]

    def post(self, request, pk):
        story = get_object_or_404(Story.objects.select_related("author"), pk=pk)
        if not can_view(request.user, story):
            raise Http404
        if story.author_id == request.user.pk:
            raise ValidationError({"detail": "This is already your status."})
        if not story.allow_reshare:
            raise PermissionDenied("The person who shared this doesn't allow sharing it.")
        copy = Story(
            author=request.user, media_type=story.media_type, text=story.text, background=story.background,
            font=story.font, alt_text=story.alt_text, title=story.title, duration_ms=story.duration_ms,
            audience=Story.FOLLOWERS, allow_reshare=_reshare_default(request.user, None),
        )
        if story.media:
            with story.media.open("rb") as source:
                copy.media.save(os.path.basename(story.media.name), ContentFile(source.read()), save=False)
        if story.thumbnail:
            with story.thumbnail.open("rb") as source:
                copy.thumbnail.save(os.path.basename(story.thumbnail.name), ContentFile(source.read()), save=False)
        copy.save()
        return Response(_serialize(request, [copy])[0], status=status.HTTP_201_CREATED)


class StoryAiImageView(APIView):
    """POST /stories/ai-image/ {prompt} — makes a picture with the image provider set in settings.

    Returns PNG bytes; the app then shows them in the normal photo preview before posting."""

    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "uploads"

    def post(self, request):
        prompt = str(request.data.get("prompt", "")).strip()
        if not 3 <= len(prompt) <= 500:
            raise ValidationError({"prompt": "Describe the picture in 3 to 500 characters."})
        url = getattr(settings, "STORY_AI_IMAGE_URL", "")
        key = getattr(settings, "STORY_AI_IMAGE_API_KEY", "")
        if not url or not key:
            return Response({"detail": "AI pictures are not set up on this server yet."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        body = json.dumps({
            "model": settings.STORY_AI_IMAGE_MODEL, "prompt": prompt, "n": 1,
            "size": "1024x1792", "response_format": "b64_json",
        }).encode()
        provider_request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(provider_request, timeout=90) as response:
                payload = json.loads(response.read())
            image = base64.b64decode(payload["data"][0]["b64_json"])
        except (urllib.error.URLError, OSError, KeyError, IndexError, TypeError, ValueError):
            return Response({"detail": "The picture could not be made. Try again."}, status=status.HTTP_502_BAD_GATEWAY)
        return HttpResponse(image, content_type="image/png")


class StoryDetailView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def _story(self, request, pk):
        story = get_object_or_404(Story.objects.select_related("author"), pk=pk)
        if not can_view(request.user, story):
            raise Http404
        return story

    def get(self, request, pk):
        story = self._story(request, pk)
        seen = set(StoryView.objects.filter(viewer=request.user, story=story).values_list("story_id", flat=True))
        return Response(_serialize(request, [story], seen)[0])

    def delete(self, request, pk):
        story = get_object_or_404(Story, pk=pk, author=request.user)
        story.delete_files()
        story.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class StoryMediaView(APIView):
    """Serves story media for a valid signed link (no JWT, so <img>/<video> can use it)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    throttle_classes = []

    def get(self, request, pk):
        kind = check_media_token(pk, request.query_params.get("t", ""))
        if kind is None:
            raise PermissionDenied("This link has expired. Reload the story.")
        story = get_object_or_404(Story, pk=pk)
        if not story.is_active and not story.highlight_items.exists():
            raise Http404
        field = story.media if kind == "media" else story.thumbnail
        if not field:
            raise Http404
        if kind == "thumb" or story.media_type == Story.IMAGE:
            content_type = "image/webp"
        elif story.media_type == Story.AUDIO:
            content_type = AUDIO_CONTENT_TYPES.get(field.name.rsplit(".", 1)[-1], "audio/mp4")
        else:
            content_type = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm"}.get(field.name.rsplit(".", 1)[-1], "video/mp4")
        return ranged_file_response(request, field, content_type)


class StoryViewedView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        story = get_object_or_404(Story, pk=pk)
        if not can_view(request.user, story):
            raise Http404
        if story.author_id != request.user.pk:
            try:
                with transaction.atomic():
                    _, created = StoryView.objects.get_or_create(story=story, viewer=request.user)
                    if created:
                        Story.objects.filter(pk=story.pk).update(view_count=F("view_count") + 1)
            except IntegrityError:
                pass  # two tabs marked it at once; already counted
        return Response({"seen": True})


class StoryViewersView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, pk):
        story = get_object_or_404(Story, pk=pk, author=request.user)
        views = list(story.views.select_related("viewer").order_by("-viewed_at")[:500])
        people = {u.pk: u for u in people_queryset().filter(pk__in=[v.viewer_id for v in views])}
        relations = relationship_map(request.user, people.keys())
        return Response({
            "count": story.view_count,
            "viewers": [
                {"viewed_at": v.viewed_at, "person": PersonSerializer(people[v.viewer_id], context={"relations": relations}).data}
                for v in views if v.viewer_id in people
            ],
        })


class StoryReplyView(APIView):
    """Reply privately to a story; arrives as a direct message, like Instagram."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        story = get_object_or_404(Story.objects.select_related("author"), pk=pk)
        if not can_view(request.user, story):
            raise Http404
        if story.author_id == request.user.pk:
            raise ValidationError({"body": "You can't reply to your own story."})
        body = str(request.data.get("body", "")).strip()
        if not body:
            raise ValidationError({"body": "Write a reply."})
        if len(body) > 1000:
            raise ValidationError({"body": "Replies can be at most 1000 characters."})
        label = "photo" if story.media_type == Story.IMAGE else "video" if story.media_type == Story.VIDEO else "story"
        from apps.safety.services import is_blocked_between

        if is_blocked_between(request.user, story.author):
            raise Http404
        conversation = get_or_create_direct_conversation(request.user, story.author)
        message = send_message(conversation, request.user, f"↩ Replied to your {label}: {body}")
        return Response({"conversation_id": conversation.pk, "message_id": message.pk}, status=status.HTTP_201_CREATED)


class StoryUserView(APIView):
    """GET /stories/user/<username>/ — a person's active stories you may watch (for their profile ring)."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, username):
        author = get_object_or_404(User, username=username, is_active=True)
        stories = list(visible_stories(request.user).filter(author=author).order_by("created_at"))
        seen_ids = set(StoryView.objects.filter(viewer=request.user, story__in=stories).values_list("story_id", flat=True))
        return Response(_serialize(request, stories, seen_ids))


class _AudienceListView(APIView):
    """Manage a per-user list (close friends / hidden from) of other members."""

    permission_classes = [permissions.IsAuthenticated]
    model = None
    owner_field = "owner"
    member_field = None

    def get(self, request):
        ids = self.model.objects.filter(owner=request.user).values_list(f"{self.member_field}_id", flat=True)
        users = list(people_queryset().filter(pk__in=list(ids)).order_by("username"))
        relations = relationship_map(request.user, [u.pk for u in users])
        return Response(PersonSerializer(users, many=True, context={"relations": relations}).data)

    def put(self, request, username):
        member = get_object_or_404(User, username=username, is_active=True)
        if member.pk == request.user.pk:
            raise ValidationError({"detail": "You can't add yourself."})
        self.model.objects.get_or_create(owner=request.user, **{self.member_field: member})
        return Response({"username": member.username, "added": True})

    def delete(self, request, username):
        member = get_object_or_404(User, username=username)
        self.model.objects.filter(owner=request.user, **{self.member_field: member}).delete()
        return Response({"username": member.username, "added": False})


class CloseFriendsView(_AudienceListView):
    model = CloseFriend
    member_field = "friend"


class HiddenFromView(_AudienceListView):
    model = StoryHiddenFrom
    member_field = "hidden_user"


class HighlightsView(APIView):
    """GET /stories/highlights/user/<username>/ — a profile's highlights with their stories.
    POST /stories/highlights/ {title, story_ids} — create one from your stories."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, username=None):
        from .access import highlight_audience_ok
        from .models import StoryHighlight

        owner = get_object_or_404(User, username=username, is_active=True)
        result = []
        for highlight in StoryHighlight.objects.filter(owner=owner).prefetch_related("stories__author__profile"):
            stories = [s for s in highlight.stories.order_by("highlight_items__added_at") if highlight_audience_ok(request.user, s)]
            if not stories:
                continue
            data = _serialize(request, stories)
            cover = next((item["thumbnail_url"] or item["media_url"] for item in data if item["media_type"] == "image" or item["thumbnail_url"]), "")
            result.append({"id": highlight.pk, "title": highlight.title, "cover_url": cover, "stories": data,
                           "is_own": owner.pk == request.user.pk, "background": stories[0].background})
        return Response(result)

    def post(self, request, username=None):
        from .models import StoryHighlight, StoryHighlightItem

        title = str(request.data.get("title", "")).strip()[:40]
        if not title:
            raise ValidationError({"title": "Give the highlight a name."})
        ids = request.data.get("story_ids") or []
        if not isinstance(ids, list):
            raise ValidationError({"story_ids": "Send a list of story ids."})
        stories = list(Story.objects.filter(author=request.user, pk__in=ids))
        if not stories:
            raise ValidationError({"story_ids": "Choose at least one of your stories."})
        if StoryHighlight.objects.filter(owner=request.user).count() >= 50:
            raise ValidationError({"title": "You can have at most 50 highlights."})
        highlight = StoryHighlight.objects.create(owner=request.user, title=title)
        StoryHighlightItem.objects.bulk_create([StoryHighlightItem(highlight=highlight, story=s) for s in stories], ignore_conflicts=True)
        return Response({"id": highlight.pk, "title": highlight.title}, status=status.HTTP_201_CREATED)


class HighlightDetailView(APIView):
    """PATCH /stories/highlights/<id>/ {title?, add?: [ids], remove?: [ids]}; DELETE removes the highlight."""

    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, pk):
        from .models import StoryHighlight, StoryHighlightItem

        highlight = get_object_or_404(StoryHighlight, pk=pk, owner=request.user)
        if "title" in request.data:
            title = str(request.data.get("title", "")).strip()[:40]
            if not title:
                raise ValidationError({"title": "Give the highlight a name."})
            highlight.title = title
            highlight.save(update_fields=["title", "updated_at"])
        add = [s for s in Story.objects.filter(author=request.user, pk__in=request.data.get("add") or [])]
        StoryHighlightItem.objects.bulk_create([StoryHighlightItem(highlight=highlight, story=s) for s in add], ignore_conflicts=True)
        remove = request.data.get("remove") or []
        if remove:
            StoryHighlightItem.objects.filter(highlight=highlight, story_id__in=remove).delete()
        if not highlight.items.exists():
            highlight.delete()
            return Response({"deleted": True})
        return Response({"id": highlight.pk, "title": highlight.title, "count": highlight.items.count()})

    def delete(self, request, pk):
        from .models import StoryHighlight

        get_object_or_404(StoryHighlight, pk=pk, owner=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class MyRecentStoriesView(APIView):
    """GET /stories/mine/ — your stories (active or already in highlights) to pick from."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from django.db.models import Q

        stories = Story.objects.filter(author=request.user).filter(Q(expires_at__gt=timezone.now()) | Q(highlight_items__isnull=False)).distinct().order_by("-created_at")[:100]
        return Response(_serialize(request, list(stories)))
