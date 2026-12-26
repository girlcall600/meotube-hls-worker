
import os
import sys
import json
import uuid
import subprocess
import tempfile

from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit, unquote

from supabase import create_client


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ.get(
    "SUPABASE_SERVICE_ROLE_KEY", ""
).strip()

VIDEO_BUCKET = os.environ.get(
    "VIDEO_BUCKET", "MeoTube-videos"
).strip()

MAX_VIDEOS_PER_RUN = int(
    os.environ.get("MAX_VIDEOS_PER_RUN", "5")
)
MAX_HLS_ATTEMPTS = int(
    os.environ.get("MAX_HLS_ATTEMPTS", "5")
)
STALE_PROCESSING_MINUTES = int(
    os.environ.get("STALE_PROCESSING_MINUTES", "90")
)

RUN_ID = os.environ.get("GITHUB_RUN_ID", "local")
RUN_ATTEMPT = os.environ.get("GITHUB_RUN_ATTEMPT", "1")


RENDITIONS = [
    {"height": 720, "width": 1280, "bitrate": "2800k"},
    {"height": 480, "width": 854, "bitrate": "1400k"},
    {"height": 360, "width": 640, "bitrate": "800k"},
    {"height": 240, "width": 426, "bitrate": "400k"},
    {"height": 144, "width": 256, "bitrate": "220k"},
]


def require_environment():
    if not SUPABASE_URL:
        raise RuntimeError("SUPABASE_URL is missing.")

    if not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError(
            "SUPABASE_SERVICE_ROLE_KEY is missing."
        )

    if MAX_VIDEOS_PER_RUN < 1:
        raise RuntimeError("MAX_VIDEOS_PER_RUN must be at least 1.")

    if MAX_HLS_ATTEMPTS < 1:
        raise RuntimeError("MAX_HLS_ATTEMPTS must be at least 1.")

    if STALE_PROCESSING_MINUTES < 1:
        raise RuntimeError("STALE_PROCESSING_MINUTES must be at least 1.")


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


def sweep_and_recover_queue(supabase):
    eligible = (
        supabase.table("videos")
        .update({
            "hls_status": "queued",
            "hls_error": None,
        })
        .eq("hls_status", "not_started")
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .execute()
    )

    now = datetime.now(timezone.utc)
    retry_delays = {1: 5, 2: 15, 3: 30, 4: 60}
    retried = 0

    for attempt, delay_minutes in retry_delays.items():
        cutoff = (now - timedelta(minutes=delay_minutes)).isoformat()
        result = (
            supabase.table("videos")
            .update({"hls_status": "queued"})
            .eq("hls_status", "failed")
            .eq("hls_attempt_count", attempt)
            .lt("hls_last_attempt_at", cutoff)
            .eq("is_short", False)
            .eq("status", "approved")
            .eq("moderation_status", "clear")
            .eq("copyright_status", "clear")
            .execute()
        )
        retried += len(result.data or [])

    stale_cutoff = (
        now - timedelta(minutes=STALE_PROCESSING_MINUTES)
    ).isoformat()

    recovered = (
        supabase.table("videos")
        .update({
            "hls_status": "queued",
            "hls_error": "Recovered automatically after a worker timeout.",
        })
        .eq("hls_status", "processing")
        .lt("hls_last_attempt_at", stale_cutoff)
        .lt("hls_attempt_count", MAX_HLS_ATTEMPTS)
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .execute()
    )

    exhausted = (
        supabase.table("videos")
        .update({
            "hls_status": "failed",
            "hls_error": (
                "Worker stopped during the final allowed attempt. "
                "Admin review is required."
            ),
        })
        .eq("hls_status", "processing")
        .lt("hls_last_attempt_at", stale_cutoff)
        .gte("hls_attempt_count", MAX_HLS_ATTEMPTS)
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .execute()
    )

    print(
        "Queue maintenance: "
        f"newly queued={len(eligible.data or [])}, "
        f"retries released={retried}, "
        f"stale jobs recovered={len(recovered.data or [])}, "
        f"exhausted stale jobs={len(exhausted.data or [])}"
    )


def get_queued_videos(supabase):
    result = (
        supabase.table("videos")
        .select(
            "id,user_id,title,video_url,is_short,status,"
            "moderation_status,copyright_status,hls_status,"
            "hls_attempt_count"
        )
        .eq("hls_status", "queued")
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .order("created_at", desc=False)
        .limit(20)
        .execute()
    )

    return result.data or []


def claim_video(supabase, video):
    video_id = video["id"]
    attempt_count = int(video.get("hls_attempt_count") or 0)
    result = (
        supabase.table("videos")
        .update({
            "hls_status": "processing",
            "hls_error": None,
            "hls_attempt_count": attempt_count + 1,
            "hls_last_attempt_at": datetime.now(timezone.utc).isoformat(),
        })
        .eq("id", video_id)
        .eq("hls_status", "queued")
        .eq("hls_attempt_count", attempt_count)
        .eq("is_short", False)
        .eq("status", "approved")
        .eq("moderation_status", "clear")
        .eq("copyright_status", "clear")
        .execute()
    )

    return bool(result.data)


def get_next_video(supabase):
    videos = get_queued_videos(supabase)

    for video in videos:
        video_id = video.get("id")

        if not video_id:
            continue

        if claim_video(supabase, video):
            print(
                f"Claimed video: {video_id} - "
                f"{video.get('title', '')}"
            )
            return video

    return None


def download_source(supabase, video_url, destination):
    if not video_url:
        raise RuntimeError("Source video URL is missing.")

    source_path = str(video_url).strip()

    if source_path.startswith(("http://", "https://")):
        parsed = urlsplit(source_path)

        marker = f"/storage/v1/object/{VIDEO_BUCKET}/"

        if marker not in parsed.path:
            raise RuntimeError(
                "Source URL is not from the expected private bucket."
            )

        source_path = parsed.path.split(marker, 1)[1]

    source_path = unquote(source_path).lstrip("/")

    if not source_path:
        raise RuntimeError("Source storage path is empty.")

    response = (
        supabase.storage
        .from_(VIDEO_BUCKET)
        .download(source_path)
    )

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
        dict(rendition)
        for rendition in RENDITIONS
        if rendition["height"] <= source_height
    ]

    if not selected:
        raise RuntimeError(
            "Source video is below 144p; refusing to upscale it."
        )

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
            "-vf",
            (
                (
                f"scale=w='min({width},iw)':"
                f"h='min({height},ih)':"
                "force_original_aspect_ratio=decrease:"
                "force_divisible_by=2"
            )
            ),
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-b:v", bitrate,
            "-maxrate", bitrate,
            "-bufsize",
            str(int(bitrate[:-1]) * 2) + "k",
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
            raise RuntimeError(
                f"Missing playlist: {output_file.name}"
            )

        playlist_text = output_file.read_text(
            encoding="utf-8"
        )

        if "#EXTM3U" not in playlist_text:
            raise RuntimeError(
                f"Invalid playlist: {output_file.name}"
            )

        if "#EXTINF:" not in playlist_text:
            raise RuntimeError(
                f"Playlist has no media segments: {output_file.name}"
            )

        segments = [
            line.strip()
            for line in playlist_text.splitlines()
            if line.strip().endswith(".ts")
        ]

        if not segments:
            raise RuntimeError(
                f"No TS segments found: {output_file.name}"
            )

        for segment in segments:
            if not (output_dir / segment).is_file():
                raise RuntimeError(
                    f"Missing segment: {segment}"
                )

        actual_width, actual_height = probe_video(
            output_dir / segments[0]
        )
        rendition["actual_width"] = actual_width
        rendition["actual_height"] = actual_height

    create_master_playlist(output_dir, renditions)


def create_master_playlist(output_dir, renditions):
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
    ]

    for rendition in renditions:
        height = rendition["height"]
        bitrate = int(rendition["bitrate"][:-1]) * 1000
        width = rendition["actual_width"]
        actual_height = rendition["actual_height"]

        lines.append(
            f"#EXT-X-STREAM-INF:BANDWIDTH={bitrate},"
            f"RESOLUTION={width}x{actual_height}"
        )

        lines.append(f"{height}p.m3u8")

    master = output_dir / "master.m3u8"

    master.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )


def upload_hls(supabase, output_dir, storage_folder):
    uploaded_files = []

    for file_path in sorted(output_dir.iterdir()):
        if not file_path.is_file():
            continue

        relative_path = (
            f"{storage_folder}/{file_path.name}"
        )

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
        downloaded = (
            supabase.storage
            .from_(VIDEO_BUCKET)
            .download(path)
        )

        if not downloaded:
            raise RuntimeError(
                f"Could not verify uploaded file: {path}"
            )

        if path.endswith(".m3u8"):
            text_content = downloaded.decode(
                "utf-8",
                errors="replace",
            )

            if "#EXTM3U" not in text_content:
                raise RuntimeError(
                    f"Uploaded playlist is invalid: {path}"
                )


def mark_ready(supabase, video_id, master_path):
    processed_at = datetime.now(
        timezone.utc
    ).isoformat()

    result = (
        supabase.table("videos")
        .update({
            "hls_status": "ready",
            "hls_master_path": master_path,
            "hls_error": None,
            "hls_processed_at": processed_at,
        })
        .eq("id", video_id)
        .eq("hls_status", "processing")
        .execute()
    )

    if not result.data:
        raise RuntimeError(
            "Could not mark the video as ready."
        )


def mark_failed(supabase, video_id, error):
    message = str(error)[:2000]

    try:
        result = (
            supabase.table("videos")
            .update({
                "hls_status": "failed",
                "hls_error": message,
            })
            .eq("id", video_id)
            .eq("hls_status", "processing")
            .execute()
        )

        if not result.data:
            print(
                f"WARNING: Could not update failed status "
                f"for {video_id}"
            )

    except Exception as update_error:
        print(
            f"Could not update failure status: {update_error}"
        )


def process_video(supabase, video):
    video_id = video["id"]

    print(f"Starting HLS processing: {video_id}")
    print(f"Title: {video.get('title', '')}")

    try:
        with tempfile.TemporaryDirectory(
            prefix="meotube-hls-"
        ) as temp:

            work_dir = Path(temp)
            source = work_dir / "source.mp4"
            output_dir = work_dir / "hls"

            download_source(
                supabase,
                video.get("video_url"),
                source,
            )

            _, source_height = probe_video(source)

            renditions = select_renditions(
                source_height
            )

            encode_hls(
                source,
                output_dir,
                renditions,
            )

            unique_folder = (
                f"hls/{video_id}/"
                f"run-{RUN_ID}-{RUN_ATTEMPT}-"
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

            master_path = (
                f"{unique_folder}/master.m3u8"
            )

            mark_ready(
                supabase,
                video_id,
                master_path,
            )

            print("HLS PROCESSING SUCCESS")
            print(f"Video ID: {video_id}")
            print(f"Master: {master_path}")
            print(
                f"Uploaded files: {len(uploaded_files)}"
            )

            return True

    except Exception as error:
        print(
            f"HLS PROCESSING FAILED for {video_id}: {error}",
            file=sys.stderr,
        )

        mark_failed(
            supabase,
            video_id,
            error,
        )

        return False


def main():
    require_environment()

    supabase = create_client(
        SUPABASE_URL,
        SUPABASE_SERVICE_ROLE_KEY,
    )

    processed = 0
    successful = 0
    failed = 0

    print("MeoTube automatic HLS worker started.")
    print(
        f"Maximum videos in this run: "
        f"{MAX_VIDEOS_PER_RUN}"
    )
    print(f"Maximum attempts per video: {MAX_HLS_ATTEMPTS}")

    sweep_and_recover_queue(supabase)

    while processed < MAX_VIDEOS_PER_RUN:
        video = get_next_video(supabase)

        if video is None:
            print("No more eligible queued videos.")
            break

        processed += 1

        if process_video(supabase, video):
            successful += 1
        else:
            failed += 1

    print("================================")
    print("HLS WORKER RUN COMPLETED")
    print(f"Processed: {processed}")
    print(f"Successful: {successful}")
    print(f"Failed: {failed}")
    print("================================")


if __name__ == "__main__":
    try:
        main()

    except Exception as error:
        print(
            f"WORKER FAILED: {error}",
            file=sys.stderr,
        )
        sys.exit(1)
