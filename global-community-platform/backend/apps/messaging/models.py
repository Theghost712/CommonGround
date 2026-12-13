from django.conf import settings
from django.db import models


class Conversation(models.Model):
    DIRECT = "direct"
    GROUP = "group"
    TYPE_CHOICES = [(DIRECT, "Direct"), (GROUP, "Group")]

    conversation_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default=DIRECT, db_index=True)
    title = models.CharField(max_length=120, blank=True)
    # Disappearing messages: new messages are deleted this many seconds after sending (0 = off).
    disappear_seconds = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_conversations")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.title or f"{self.conversation_type.title()} conversation #{self.pk}"


class ConversationMember(models.Model):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    ROLE_CHOICES = [(OWNER, "Owner"), (ADMIN, "Administrator"), (MEMBER, "Member")]

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_memberships")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=MEMBER)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_read_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["conversation", "user"], name="unique_conversation_member")]
        indexes = [models.Index(fields=["user", "is_active", "conversation"])]
        ordering = ["joined_at"]

    def __str__(self):
        return f"{self.user} in {self.conversation}"


class Message(models.Model):
    TEXT, PHOTO, VIDEO, VOICE, POST, SYSTEM = "text", "photo", "video", "voice", "post", "system"
    FILE, LOCATION, EVENT, POLL = "file", "location", "event", "poll"
    KINDS = [(TEXT, "Text"), (PHOTO, "Photo"), (VIDEO, "Video"), (VOICE, "Voice message"), (POST, "Shared post"), (SYSTEM, "Notice"),
             (FILE, "File"), (LOCATION, "Location"), (EVENT, "Community event"), (POLL, "Poll")]
    MEDIA_KINDS = (PHOTO, VIDEO, VOICE, FILE)

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_chat_messages")
    kind = models.CharField(max_length=8, choices=KINDS, default=TEXT)
    body = models.TextField(max_length=4000, blank=True)
    # Photos are re-encoded WebP, videos H.264 MP4 (apps/common/video.py), voice AAC M4A.
    media = models.FileField(upload_to="chat/%Y/%m/", blank=True)
    # Files keep their (sanitised) name; they are served as downloads.
    file_name = models.CharField(max_length=255, blank=True, default="")
    # Location messages.
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    # Event messages: a community event shared into the chat.
    shared_event = models.ForeignKey("events.CommunityEvent", null=True, blank=True, on_delete=models.SET_NULL, related_name="shares_in_chat")
    thumbnail = models.FileField(upload_to="chat/thumbs/%Y/%m/", blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    processing = models.CharField(max_length=8, blank=True, default="", db_index=True)
    processing_started_at = models.DateTimeField(null=True, blank=True)
    processing_attempts = models.PositiveSmallIntegerField(default=0)
    # End-to-end encryption (text in phase 1). The server stores only ciphertext for these messages.
    encrypted = models.BooleanField(default=False)
    ciphertext = models.TextField(blank=True, default="")
    key_epoch = models.PositiveIntegerField(null=True, blank=True)
    # View once: each recipient can open the photo/video a single time; then it's deleted.
    view_once = models.BooleanField(default=False)
    shared_post = models.ForeignKey("discussions.Discussion", null=True, blank=True, on_delete=models.SET_NULL, related_name="shares_in_chat")
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    def delete_files(self):
        for field in (self.media, self.thumbnail):
            if field:
                try:
                    field.delete(save=False)
                except Exception:
                    pass

    @property
    def preview(self):
        """One line for chat lists and notifications."""
        if self.deleted_at:
            return "Message deleted"
        if self.encrypted:
            return "🔒 Encrypted message"
        if self.kind == self.FILE:
            return f"📎 {self.file_name or 'File'}"
        if self.kind == self.LOCATION:
            return "📍 Location"
        if self.kind == self.EVENT:
            return f"📅 {self.shared_event.title}" if self.shared_event_id and self.shared_event else "📅 Event"
        if self.kind == self.POLL:
            return "📊 Poll"
        labels = {self.PHOTO: "📷 Photo", self.VIDEO: "🎥 Video", self.VOICE: "🎤 Voice message", self.POST: "↗ Shared a post"}
        if self.kind in labels:
            label = ("👁 View-once " + labels[self.kind].split(" ", 1)[1].lower()) if self.view_once else labels[self.kind]
            return f"{label}: {self.body}" if self.body and not self.view_once else label
        return self.body

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["conversation", "created_at"])]

    def __str__(self):
        return f"Message #{self.pk} from {self.sender}"


class ChatPoll(models.Model):
    """A poll sent into a chat. Votes can be changed; results are visible to everyone in the chat."""

    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name="poll")
    question = models.CharField(max_length=300)
    allows_multiple = models.BooleanField(default=False)

    def __str__(self):
        return self.question


class ChatPollOption(models.Model):
    poll = models.ForeignKey(ChatPoll, on_delete=models.CASCADE, related_name="options")
    text = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]


class ChatPollVote(models.Model):
    option = models.ForeignKey(ChatPollOption, on_delete=models.CASCADE, related_name="votes")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_poll_votes")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["option", "user"], name="chat_one_vote_per_option")]


class MessageOpen(models.Model):
    """A recipient opened a view-once photo or video."""

    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="opens")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="opened_messages")
    opened_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["message", "user"], name="one_open_per_user")]


class MessageReadReceipt(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="read_receipts")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="chat_read_receipts")
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["message", "user"], name="unique_message_read_receipt")]
        indexes = [models.Index(fields=["user", "read_at"])]

    def __str__(self):
        return f"{self.user} read message #{self.message_id}"

class UserPresence(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="presence",
    )

    is_online = models.BooleanField(default=False, db_index=True)

    last_seen = models.DateTimeField(
        null=True,
        blank=True,
    )

    active_connections = models.PositiveIntegerField(default=0)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "User presences"

    def __str__(self):
        status = "Online" if self.is_online else "Offline"
        return f"{self.user.username} - {status}"


class DeviceKey(models.Model):
    """A device's public key for end-to-end encryption (X25519). The private key never leaves the phone."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="device_keys")
    device_id = models.CharField(max_length=64)
    public_key = models.CharField(max_length=64)  # base64 of the 32-byte public key
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "device_id"], name="unique_device_key_per_user")]

    def __str__(self):
        return f"Device {self.device_id} of {self.user}"


class ChatKeyEnvelope(models.Model):
    """A conversation's secret key, wrapped for one device. Only that device can unwrap it."""

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="key_envelopes")
    device = models.ForeignKey(DeviceKey, on_delete=models.CASCADE, related_name="key_envelopes")
    epoch = models.PositiveIntegerField()
    wrapped_key = models.CharField(max_length=512)  # base64(ephemeral public key || AES-GCM(wrapping key, chat key))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["conversation", "device", "epoch"], name="unique_chat_key_envelope")]


class KeyBackup(models.Model):
    """The user's private keys, encrypted on the phone with a key derived from their backup PIN. The server cannot read it."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="e2ee_backup")
    salt = models.CharField(max_length=64)
    iterations = models.PositiveIntegerField()
    blob = models.TextField(max_length=20000)
    updated_at = models.DateTimeField(auto_now=True)
