
import os
import sys
import json
import uuid
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests
from supabase import create_client


EXPECTED_TEST_VIDEO_ID = "780fed85-9849-4a57-bd83-425bc79bafae"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ.get(
    "SUPABASE_SERVICE_ROLE_KEY", ""
).strip()

VIDEO_BUCKET = os.environ.get("VIDEO_BUCKET", "MeoTube-videos").strip()
TEST_VIDEO_ID = os.environ.get("TEST_VIDEO_ID", "").strip()

RENDITIONS = [
    {"height": 1080, "width": 1920, "bitrate": "5000k"},
    {"height": 720, "width": 1280, "bitrate": "2800k"},
    {"height": 480, "width": 854, "bitrate": "1400k"},
    {"height": 360, "width": 640, "bitrate": "800k"},
]

RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
RUN_ATTEMPT = os.environ.get("GITHUB_RUN_ATTEMPT", "1")


def require_environment():
    if not SUPABASE_URL:
        raise RuntimeError("SUPABASE_URL is missing.")

    if not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY is missing.")

    if TEST_VIDEO_ID != EXPECTED_TEST_VIDEO_ID:
        raise RuntimeError(
            "TEST_VIDEO_ID does not match the approved test video."
        )


def run_command(command):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(
            "Command failed:\n"
            + " ".join(command)
            + "\n"
            + result.stderr[-6000:]
        )

    return result.stdout


def get_video(supabase):
    result = (
        supabase.table("videos")
        .select(
            "id,user_id,title,video_url,is_short,status,"
            "moderation_status,copyright_status,hls_status"
        )
        .eq("id", EXPECTED_TEST_VIDEO_ID)
        .eq("hls_status", "queued")
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .limit(1)
        .execute()
    )

    if not result.data:
        raise RuntimeError(
            "The exact test video is not eligible or is not queued."
        )

    return result.data[0]


def claim_video(supabase, video_id):
    result = (
        supabase.table("videos")
        .update({"hls_status": "processing", "hls_error": None})
        .eq("id", video_id)
        .eq("hls_status", "queued")
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .execute()
    )

    if not result.data:
        raise RuntimeError("Could not claim the queued test video.")


def download_source(supabase, video_url, destination):
    if not video_url:
        raise RuntimeError("Source video URL is missing.")

    source_path = video_url

    if source_path.startswith("http://") or source_path.startswith("https://"):
        marker = f"/storage/v1/object/{VIDEO_BUCKET}/"

        if marker not in source_path:
            raise RuntimeError(
                "Source URL is not from the expected private bucket."
            )

        source_path = source_path.split(marker, 1)[1].split("?", 1)[0]

    source_path = source_path.lstrip("/")

    response = supabase.storage.from_(VIDEO_BUCKET).download(source_path)

    if not response:
        raise RuntimeError("Source video download returned no data.")

    destination.write_bytes(response)

    if not destination.exists() or destination.stat().st_size == 0:
        raise RuntimeError("Downloaded source file is empty.")


def probe_video(source):
    output = run_command([
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "json",
        str(source),
    ])

    data = json.loads(output)
    streams = data.get("streams", [])

    if not streams:
        raise RuntimeError("No video stream found.")

    width = int(streams[0]["width"])
    height = int(streams[0]["height"])

    if width <= 0 or height <= 0:
        raise RuntimeError("Invalid video dimensions.")

    return width, height


def select_renditions(source_height):
    selected = [
        rendition
        for rendition in RENDITIONS
        if rendition["height"] <= source_height
    ]

    if not selected:
        selected = [RENDITIONS[-1]]

    return selected


def encode_hls(source, output_dir, renditions):
    output_dir.mkdir(parents=True, exist_ok=True)

    for rendition in renditions:
        height = rendition["height"]
        width = rendition["width"]
        bitrate = rendition["bitrate"]

        output_file = output_dir / f"{height}p.m3u8"
        segment_pattern = output_dir / f"{height}p_%05d.ts"

        run_command([
            "ffmpeg",
            "-y",
            "-i", str(source),
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-vf", f"scale=w={width}:h={height}:force_original_aspect_ratio=decrease",
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-b:v", bitrate,
            "-maxrate", bitrate,
            "-bufsize", str(int(bitrate[:-1]) * 2) + "k",
            "-c:a", "aac",
            "-b:a", "128k",
            "-ac", "2",
            "-f", "hls",
            "-hls_time", "4",
            "-hls_playlist_type", "vod",
            "-hls_segment_filename", str(segment_pattern),
            str(output_file),
        ])

        if not output_file.exists():
            raise RuntimeError(f"Missing playlist: {output_file.name}")

        playlist_text = output_file.read_text(encoding="utf-8")

        if "#EXTM3U" not in playlist_text:
            raise RuntimeError(f"Invalid playlist: {output_file.name}")

        if "#EXTINF:" not in playlist_text:
            raise RuntimeError(f"Playlist has no media segments: {output_file.name}")

    create_master_playlist(output_dir, renditions)


def create_master_playlist(output_dir, renditions):
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]

    for rendition in renditions:
        height = rendition["height"]
        bitrate = int(rendition["bitrate"][:-1]) * 1000

        lines.append(
            f"#EXT-X-STREAM-INF:BANDWIDTH={bitrate},"
            f"RESOLUTION={rendition['width']}x{height}"
        )
        lines.append(f"{height}p.m3u8")

    master = output_dir / "master.m3u8"
    master.write_text("\n".join(lines) + "\n", encoding="utf-8")


def upload_hls(supabase, output_dir, storage_folder):
    uploaded_files = []

    for file_path in sorted(output_dir.iterdir()):
        if not file_path.is_file():
            continue

        relative_path = f"{storage_folder}/{file_path.name}"
        content_type = (
            "application/vnd.apple.mpegurl"
            if file_path.suffix == ".m3u8"
            else "video/mp2t"
        )

        with file_path.open("rb") as file_handle:
            supabase.storage.from_(VIDEO_BUCKET).upload(
                relative_path,
                file_handle.read(),
                {
                    "content-type": content_type,
                    "x-upsert": "false",
                },
            )

        uploaded_files.append(relative_path)

    if not uploaded_files:
        raise RuntimeError("No HLS files were uploaded.")

    return uploaded_files


def verify_uploads(supabase, uploaded_files):
    for path in uploaded_files:
        downloaded = supabase.storage.from_(VIDEO_BUCKET).download(path)

        if not downloaded:
            raise RuntimeError(f"Could not verify uploaded file: {path}")

        if path.endswith(".m3u8"):
            text_content = downloaded.decode("utf-8", errors="replace")

            if "#EXTM3U" not in text_content:
                raise RuntimeError(f"Uploaded playlist is invalid: {path}")


def mark_ready(supabase, video_id, master_path):
    result = (
        supabase.table("videos")
        .update({
            "hls_status": "ready",
            "hls_master_path": master_path,
            "hls_error": None,
            "hls_processed_at": "now()",
        })
        .eq("id", video_id)
        .eq("hls_status", "processing")
        .execute()
    )

    if not result.data:
        raise RuntimeError("Could not mark the video as ready.")


def mark_failed(supabase, video_id, error):
    message = str(error)[:2000]

    try:
        (
            supabase.table("videos")
            .update({
                "hls_status": "failed",
                "hls_error": message,
            })
            .eq("id", video_id)
            .eq("hls_status", "processing")
            .execute()
        )
    except Exception as update_error:
        print(f"Could not update failure status: {update_error}")


def main():
    require_environment()

    supabase = create_client(
        SUPABASE_URL,
        SUPABASE_SERVICE_ROLE_KEY,
    )

    video = get_video(supabase)
    video_id = video["id"]

    claim_video(supabase, video_id)

    try:
        with tempfile.TemporaryDirectory(prefix="meotube-hls-") as temp:
            work_dir = Path(temp)
            source = work_dir / "source.mp4"
            output_dir = work_dir / "hls"

            download_source(
                supabase,
                video.get("video_url"),
                source,
            )

            _, source_height = probe_video(source)
            renditions = select_renditions(source_height)

            encode_hls(
                source,
                output_dir,
                renditions,
            )

            unique_folder = (
                f"hls/{video_id}/test-{RUN_ID}-{RUN_ATTEMPT}-"
                f"{uuid.uuid4().hex[:8]}"
            )

            uploaded_files = upload_hls(
                supabase,
                output_dir,
                unique_folder,
            )

            verify_uploads(
                supabase,
                uploaded_files,
            )

            master_path = f"{unique_folder}/master.m3u8"

            mark_ready(
                supabase,
                video_id,
                master_path,
            )

            print("HLS TEST SUCCESS")
            print(f"Video ID: {video_id}")
            print(f"Master playlist: {master_path}")
            print(f"Uploaded files: {len(uploaded_files)}")

    except Exception as error:
        mark_failed(supabase, video_id, error)
        raise


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"WORKER FAILED: {error}", file=sys.stderr)
        sys.exit(1)
