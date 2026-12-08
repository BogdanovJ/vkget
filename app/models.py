from __future__ import annotations
from datetime import datetime
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .db import Base

def now():
    return datetime.now()


def format_published(value: datetime | None) -> str:
    """Date only when the source had no clock time."""
    if value is None:
        return ""
    if (value.hour, value.minute, value.second) == (0, 0, 0):
        return value.strftime("%d %b %Y")
    return value.strftime("%d %b %Y, %H:%M")


_STATUS_LABELS = {
    "COMPLETED": "DONE",
    "DOWNLOADING": "ACTIVE",
    "FAILED_TEMPORARY": "RETRY",
    "IGNORED_INITIAL_HISTORY": "HISTORY",
    "IGNORED_FILTER": "FILTERED",
    "IGNORED_MANUAL": "IGNORED",
    "EXPIRED": "EXPIRED",
}


def status_label(status: str | None) -> str:
    """Short badge text. Stored statuses stay unchanged."""
    text = (status or "").strip()
    return _STATUS_LABELS.get(text, text)


def shown_channel(name: str | None) -> str:
    """Hide scan leftovers such as Subscription, Unknown, and NA."""
    from .ytdlp import is_usable_channel

    text = (name or "").strip()
    return text if is_usable_channel(text) else ""


def scan_result_line(value: str | None) -> str:
    """Drop the repeated newest-date suffix. The newest line already shows it."""
    text = value or ""
    marker = " · NEWEST "
    if marker in text:
        return text.split(marker, 1)[0]
    return text

class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_url: Mapped[str] = mapped_column(Text)
    source_key: Mapped[str | None] = mapped_column(String(500), nullable=True, unique=True)
    title: Mapped[str] = mapped_column(String(500), default="Subscription")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    initial_last_n: Mapped[int] = mapped_column(Integer, default=3)
    watch_future: Mapped[bool] = mapped_column(Boolean, default=True)
    min_duration_seconds: Mapped[int] = mapped_column(Integer, default=600)
    extra_stop_words: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_scan_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    title_is_custom: Mapped[bool] = mapped_column(Boolean, default=False)
    last_scan_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    newest_video_id: Mapped[str | None] = mapped_column(String(300), nullable=True)
    newest_video_title: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    newest_video_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Comma-separated weekdays (Mon=0 … Sun=6). Blank / all days = everyday.
    scan_days: Mapped[str] = mapped_column(
        String(32),
        default="0,1,2,3,4,5,6",
        server_default="0,1,2,3,4,5,6",
    )

    videos: Mapped[list["Video"]] = relationship(
        back_populates="subscription",
        cascade="all, delete-orphan",
    )

    def display_title(self) -> str:
        from .ytdlp import PLACEHOLDER_TITLES, label_from_url

        title = (self.title or "").strip()
        if title not in PLACEHOLDER_TITLES:
            return title
        return label_from_url(self.source_url)

    def newest_video_line(self) -> str:
        when = format_published(self.newest_video_at)
        title = (self.newest_video_title or "").strip()
        video_id = (self.newest_video_id or "").strip()
        label = title or video_id
        if when and label:
            return f"{when} · {label}"
        return when or label

    def has_custom_title(self) -> bool:
        from .ytdlp import PLACEHOLDER_TITLES, is_usable_channel, label_from_url

        if self.title_is_custom:
            return True
        title = (self.title or "").strip()
        if title in PLACEHOLDER_TITLES:
            return False
        # URL-bit leftovers (@club123, playlist ids) stay upgradeable.
        if not is_usable_channel(title):
            return False
        return title != label_from_url(self.source_url)


@event.listens_for(Subscription, "before_insert")
def assign_subscription_source_key(mapper, connection, target) -> None:
    if (target.source_key or "").strip():
        return
    from .ytdlp import subscription_source_key

    target.source_key = subscription_source_key(target.source_url or "") or None


class Video(Base):
    __tablename__ = "videos"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_video_source_external"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    subscription_id: Mapped[int | None] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="CASCADE"),
        nullable=True,
    )
    source: Mapped[str] = mapped_column(String(50), default="vk")
    external_id: Mapped[str] = mapped_column(String(300))
    webpage_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(String(1000), default="Untitled")
    channel: Mapped[str] = mapped_column(String(500), default="Unknown")
    duration: Mapped[int | None] = mapped_column(Integer, nullable=True)
    upload_date: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="NEW")
    ignore_reason: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    local_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    queue_rank: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    subscription: Mapped[Subscription | None] = relationship(back_populates="videos")

    def display_title(self) -> str:
        from .ytdlp import composed_title

        return composed_title(
            self.title,
            channel=self.channel,
            upload_date=self.upload_date,
            external_id=self.external_id,
        )

    def display_upload_date(self) -> str:
        from .ytdlp import format_upload_date

        return format_upload_date(self.upload_date)

class AppState(Base):
    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class LogEvent(Base):
    __tablename__ = "log_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, index=True)
    level: Mapped[str] = mapped_column(String(16), default="INFO", index=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    message: Mapped[str] = mapped_column(Text, default="")


class VpnProfile(Base):
    __tablename__ = "vpn_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    vpn_type: Mapped[str] = mapped_column(String(20), default="openvpn")
    config_text: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback_to_direct: Mapped[bool] = mapped_column(Boolean, default=True)
    last_connected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_failed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_exit_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    last_exit_country: Mapped[str | None] = mapped_column(String(8), nullable=True)
    last_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    successful_connections: Mapped[int] = mapped_column(Integer, default=0)
    failed_connections: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    def display_type(self) -> str:
        if self.vpn_type == "wireguard":
            return "WireGuard"
        return "OpenVPN"
