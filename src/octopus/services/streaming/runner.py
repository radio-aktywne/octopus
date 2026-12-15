from collections.abc import Mapping, Sequence
from datetime import UTC
from math import ceil

from anyio import Path
from pystreams.base import Stream
from pystreams.ffmpeg import FFmpegNode, FFmpegStreamMetadata, FFmpegTeeNode
from pystreams.process import ProcessBasedStreamMetadata

from octopus.config.models import Config
from octopus.services.apis.beaver import models as bm
from octopus.services.streaming import models as m
from octopus.services.streaming.stream import LoggedStreamFactory
from octopus.utils.time import awareutcnow, isostringify


class Runner:
    """Utility class for building and running a stream."""

    def __init__(self, config: Config) -> None:
        self._config = config

    def _build_input(self, credentials: m.Credentials, port: int) -> FFmpegNode:
        timeout = credentials.expires_at - awareutcnow()
        timeout = ceil(timeout.total_seconds() * 1000000)
        timeout = max(timeout, 0)

        target = f"srt://{self._config.server.host}:{port}"

        return FFmpegNode(
            target=target,
            options={
                "listen_timeout": timeout,
                "mode": "listener",
                "passphrase": credentials.token,
            },
        )

    def _build_ffmpeg_fifo_options(self, options: Mapping[str, str]) -> str:
        return ":".join(f"{key}={value}" for key, value in options.items())

    def _build_ffmpeg_metadata_options(
        self, metadata: Mapping[str, str]
    ) -> Sequence[str]:
        return [f"{key}={value}" for key, value in metadata.items()]

    def _build_metadata(
        self,
        instance: bm.InstanceWithEventWithShow,
        metadata: Mapping[str, str] | None,
    ) -> Sequence[str]:
        show = instance.event.show
        start = instance.start.replace(tzinfo=instance.event.timezone).astimezone(UTC)
        end = start + instance.duration

        values = {
            **(metadata or {}),
            "end": isostringify(end),
            "event_id": str(instance.event.id),
            "event_type": str(instance.event.type),
            "show_id": str(show.id) if show is not None else "",
            "show_name": show.title if show is not None else "",
            "start": isostringify(start),
        }

        return self._build_ffmpeg_metadata_options(values)

    def _map_format(self, fmt: m.Format) -> str:
        match fmt:
            case m.Format.OGG:
                return "ogg"

    def _build_dingo_output(
        self, fmt: m.Format, *, options: Mapping[str, str] | None = None
    ) -> FFmpegNode:
        values = {
            **(options or {}),
            "f": self._map_format(fmt),
            "latency": ceil(self._config.streaming.latency.total_seconds() * 1000000),
            "linger": ceil(self._config.streaming.linger.total_seconds()),
            "mode": "caller",
        }

        match fmt:
            case m.Format.OGG:
                values = {
                    **values,
                    "page_duration": ceil(
                        self._config.streaming.ogg.page.total_seconds() * 1000000
                    ),
                }

        return FFmpegNode(target=self._config.dingo.srt.url, options=values)

    def _build_recording_output(
        self,
        path: Path,
        fmt: m.Format,
        *,
        options: Mapping[str, str] | None = None,
    ) -> FFmpegNode:
        return FFmpegNode(
            target=str(path),
            options={
                **(options or {}),
                "f": self._map_format(fmt),
            },
        )

    def _build_output(
        self,
        instance: bm.InstanceWithEventWithShow,
        fmt: m.Format,
        start: m.Start,
        metadata: Mapping[str, str] | None,
        recording: Path | None,
    ) -> FFmpegNode:
        options = {
            "acodec": "copy",
            "map": "0:a",
            "metadata:s:a": self._build_metadata(instance, metadata),
        }

        if recording is None:
            return self._build_dingo_output(
                fmt,
                options=options
                | {
                    "srt_streamid": f"#!::dingo_start={start}",
                },
            )

        return FFmpegTeeNode(
            nodes=[
                self._build_dingo_output(
                    fmt,
                    options={
                        "srt_streamid": f"#!::dingo_start={start}",
                    },
                ),
                self._build_recording_output(
                    recording,
                    fmt,
                    options={
                        "fifo_options": self._build_ffmpeg_fifo_options(
                            {
                                "drop_pkts_on_overflow": "1",
                                "queue_size": "1024",
                            }
                        ),
                        "onfail": "ignore",
                        "use_fifo": "1",
                    },
                ),
            ],
            options=options,
        )

    def _build_stream_metadata(
        self,
        instance: bm.InstanceWithEventWithShow,
        credentials: m.Credentials,
        port: int,
        fmt: m.Format,
        start: m.Start,
        metadata: Mapping[str, str] | None,
        recording: Path | None,
    ) -> ProcessBasedStreamMetadata:
        return FFmpegStreamMetadata(
            input=self._build_input(credentials, port),
            output=self._build_output(instance, fmt, start, metadata, recording),
            options={
                "hide_banner": True,
                "nostats": True,
            },
        )

    async def _run_stream(self, metadata: ProcessBasedStreamMetadata) -> Stream:
        return await LoggedStreamFactory().create(metadata)

    async def run(
        self,
        instance: bm.InstanceWithEventWithShow,
        credentials: m.Credentials,
        port: int,
        fmt: m.Format,
        start: m.Start,
        metadata: Mapping[str, str] | None,
        recording: Path | None,
    ) -> Stream:
        """Run the stream."""
        meta = self._build_stream_metadata(
            instance, credentials, port, fmt, start, metadata, recording
        )
        return await self._run_stream(meta)
