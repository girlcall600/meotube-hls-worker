
import os
import re
import sys
import time
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests


# --------------------------------------------------
# MeoTube HLS Worker configuration
# --------------------------------------------------

SUPABASE_URL = os.environ.get(
    "SUPABASE_URL",
    "https://gyhlyogsyrobetjydpyf.supabase.co"
).rstrip("/")

SUPABASE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("SUPABASE_SECRET_KEY")
    or ""
)

BUCKET = os.environ.get("VIDEO_BUCKET", "MeoTube-videos")
VIDEOS_TABLE = "videos"

if not SUPABASE_KEY:
    raise RuntimeError(
        "Missing GitHub Secret: SUPABASE_SERVICE_ROLE_KEY"
    )

if not SUPABASE_URL:
    raise RuntimeError("Missing SUPABASE_URL")

API = f"{SUPABASE_URL}/rest/v1"
STORAGE = f"{SUPABASE_URL}/storage/v1"

HEADERS = {
    "apikey": SUPABASE_KEY,
}

DB_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json",
}

PROFILES = [
    {"height": 360, "bitrate": "800k", "maxrate": "900k", "bufsize": "1200k", "bandwidth": 1000000},
    {"height": 480, "bitrate": "1400k", "maxrate": "1600k", "bufsize": "2400k", "bandwidth": 1800000},
    {"height": 720, "bitrate": "2800k", "maxrate": "3200k", "bufsize": "4800k", "bandwidth": 3500000},
    {"height": 1080, "bitrate": "5000k", "maxrate": "5500k", "bufsize": "7500k", "bandwidth": 6000000},
]


def log(message):
    print(f"[MeoTube HLS] {message}", flush=True)


def check_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise RuntimeError(
                f"{tool} is not installed on the GitHub runner."
            )

    log("FFmpeg and FFprobe are available.")


def db_url():
    return f"{API}/{VIDEOS_TABLE}"


def update_video(video_id, values):
    response = requests.patch(
        db_url(),
        headers={
            **DB_HEADERS,
            "Prefer": "return=minimal",
        },
        params={
            "id": f"eq.{video_id}",
        },
        json=values,
        timeout=60,
    )

    if not response.ok:
        raise RuntimeError(
            f"Database update failed ({response.status_code}): "
            f"{response.text}"
        )


def get_queued_videos():
    log("Checking Supabase for queued non-Shorts videos...")

    response = requests.get(
        db_url(),
        headers=HEADERS,
        params={
            "select": "id,title,video_url",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
            "limit": "10",
            "order": "created_at.asc",
        },
        timeout=60,
    )

    log(f"Queue request HTTP status: {response.status_code}")

    if not response.ok:
        raise RuntimeError(
            f"Queue request failed ({response.status_code}): "
            f"{response.text}"
        )

    videos = response.json()

    log(f"Queued videos found: {len(videos)}")
    return videos


def claim_video(video_id):
    """
    Atomically claim a queued video.
    Only one worker can change queued -> processing.
    """

    response = requests.patch(
        db_url(),
        headers={
            **DB_HEADERS,
            "Prefer": "return=representation",
        },
        params={
            "id": f"eq.{video_id}",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
        },
        json={
            "hls_status": "processing",
            "hls_error": None,
        },
        timeout=60,
    )

    if not response.ok:
        raise RuntimeError(
            f"Could not claim video ({response.status_code}): "
            f"{response.text}"
        )

    rows = response.json()
    return bool(rows)


def get_storage_object_path(video_url):
    """
    Accepts either a bare Storage object path or a Supabase
    Storage URL. Returns the object path inside the bucket.
    """

    value = str(video_url or "").strip()

    if not value:
        raise RuntimeError("The video_url field is empty.")

    if value.startswith("http://") or value.startswith("https://"):
        parsed = urlparse(value)
        path = unquote(parsed.path)

        patterns = [
            f"/storage/v1/object/public/{BUCKET}/",
            f"/storage/v1/object/sign/{BUCKET}/",
            f"/storage/v1/object/authenticated/{BUCKET}/",
            f"/storage/v1/object/{BUCKET}/",
        ]

        for marker in patterns:
            if marker in path:
                return path.split(marker, 1)[1].lstrip("/")

        raise RuntimeError(
            "The video URL does not point to the configured "
            f"Storage bucket: {BUCKET}"
        )

    return unquote(value).lstrip("/")


def download_original(video_url, destination):
    object_path = get_storage_object_path(video_url)
    encoded_path = quote(object_path, safe="/")

    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    log(f"Downloading original video: {object_path}")

    with requests.get(
        url,
        headers=HEADERS,
        stream=True,
        timeout=(30, 300),
    ) as response:

        if not response.ok:
            raise RuntimeError(
                f"Original video download failed "
                f"({response.status_code}): {response.text}"
            )

        total = 0

        with open(destination, "wb") as output:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    output.write(chunk)
                    total += len(chunk)

    if total == 0:
        raise RuntimeError("Downloaded video file is empty.")

    log(f"Download complete: {total / (1024 * 1024):.2f} MB")


def probe_video(video_file):
    command = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height",
        "-of", "csv=s=x:p=0",
        str(video_file),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"FFprobe failed: {result.stderr[-3000:]}"
        )

    match = re.search(r"(\d+)x(\d+)", result.stdout.strip())

    if not match:
        raise RuntimeError(
            "Could not read the video dimensions. "
            "The source may not contain a video stream."
        )

    width = int(match.group(1))
    height = int(match.group(2))

    log(f"Source video dimensions: {width}x{height}")

    return width, height


def encode_variant(
    source_file,
    output_dir,
    profile,
    source_height,
):
    target_height = min(profile["height"], source_height)

    # Keep output height even.
    target_height = max(2, target_height - (target_height % 2))

    name = f"{profile['height']}p"
    variant_dir = output_dir / name
    variant_dir.mkdir(parents=True, exist_ok=True)

    playlist = variant_dir / "index.m3u8"
    segment_pattern = variant_dir / "segment_%05d.ts"

    scale_filter = f"scale=-2:min({target_height}\\,ih)"

    command = [
        "ffmpeg",
        "-y",
        "-i", str(source_file),
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-vf", scale_filter,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-b:v", profile["bitrate"],
        "-maxrate", profile["maxrate"],
        "-bufsize", profile["bufsize"],
        "-c:a", "aac",
        "-b:a", "128k",
        "-ac", "2",
        "-ar", "44100",
        "-f", "hls",
        "-hls_time", "6",
        "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(segment_pattern),
        str(playlist),
    ]

    log(f"Encoding {name}...")

    result = subprocess.run(
        command,
        stdout=None,
        stderr=None,
        timeout=7200,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"FFmpeg encoding failed for {name} "
            f"(exit code {result.returncode})."
        )

    if not playlist.exists():
        raise RuntimeError(
            f"FFmpeg did not create the {name} playlist."
        )

    segments = list(variant_dir.glob("*.ts"))

    if not segments:
        raise RuntimeError(
            f"No HLS segments were created for {name}."
        )

    log(
        f"{name} complete: "
        f"{len(segments)} segments."
    )

    return name, profile["bandwidth"]


def create_master_playlist(output_dir, variants):
    master = output_dir / "master.m3u8"

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
    ]

    for name, bandwidth in variants:
        lines.extend([
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth}",
            f"{name}/index.m3u8",
        ])

    master.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8",
    )

    log("Master playlist created.")


def upload_file(local_file, storage_path):
    encoded_path = quote(storage_path, safe="/")
    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    if local_file.endswith(".m3u8"):
        content_type = "application/vnd.apple.mpegurl"
    elif local_file.endswith(".ts"):
        content_type = "video/mp2t"
    else:
        content_type = "application/octet-stream"

    headers = {
        **HEADERS,
        "Content-Type": content_type,
        "x-upsert": "true",
    }

    with open(local_file, "rb") as source:
        response = requests.post(
            url,
            headers=headers,
            data=source,
            timeout=300,
        )

    if not response.ok:
        raise RuntimeError(
            f"Storage upload failed "
            f"({response.status_code}): {response.text}"
        )


def upload_hls_folder(output_dir, video_id):
    base_path = f"hls/{video_id}"
    files = sorted(
        path for path in output_dir.rglob("*")
        if path.is_file()
    )

    log(f"Uploading {len(files)} HLS files to private Storage...")

    for index, local_file in enumerate(files, start=1):
        relative_path = local_file.relative_to(output_dir).as_posix()
        storage_path = f"{base_path}/{relative_path}"

        upload_file(str(local_file), storage_path)

        if index == 1 or index % 10 == 0 or index == len(files):
            log(f"Uploaded {index}/{len(files)} files.")

    return f"{base_path}/master.m3u8"


def process_video(video):
    video_id = video["id"]
    title = video.get("title") or "Untitled"

    log("----------------------------------------")
    log(f"Processing: {title}")
    log(f"Video ID: {video_id}")

    if not claim_video(video_id):
        log("Video was already claimed by another worker. Skipping.")
        return

    try:
        with tempfile.TemporaryDirectory(prefix="meotube_hls_") as temp:
            temp_dir = Path(temp)
            source_file = temp_dir / "original_video"
            output_dir = temp_dir / "hls_output"
            output_dir.mkdir(parents=True, exist_ok=True)

            download_original(
                video.get("video_url"),
                source_file,
            )

            _, source_height = probe_video(source_file)

            variants = []

            for profile in PROFILES:
                result = encode_variant(
                    source_file,
                    output_dir,
                    profile,
                    source_height,
                )
                variants.append(result)

            if not variants:
                raise RuntimeError(
                    "No HLS quality variants were generated."
                )

            create_master_playlist(output_dir, variants)

            master_path = upload_hls_folder(
                output_dir,
                video_id,
            )

            update_video(
                video_id,
                {
                    "hls_status": "ready",
                    "hls_master_path": master_path,
                    "hls_error": None,
                    "hls_processed_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ",
                        time.gmtime(),
                    ),
                },
            )

            log("SUCCESS: HLS processing completed.")
            log(f"Master playlist: {master_path}")

    except Exception as error:
        error_message = str(error)[:4000]

        log(f"FAILED: {error_message}")

        try:
            update_video(
                video_id,
                {
                    "hls_status": "failed",
                    "hls_error": error_message,
                },
            )
            log("Video status updated to failed.")
        except Exception as update_error:
            log(
                "Could not update failed status: "
                f"{update_error}"
            )

        raise


def main():
    log("MeoTube HLS Worker starting...")
    log(f"Supabase project: {SUPABASE_URL}")
    log(f"Private bucket: {BUCKET}")

    check_tools()

    videos = get_queued_videos()

    if not videos:
        log("No queued videos. Worker finished.")
        return

    failures = 0

    for video in videos:
        try:
            process_video(video)
        except Exception as error:
            failures += 1
            log(f"Video processing error: {error}")

    log(
        f"Worker finished. "
        f"Videos found: {len(videos)}, "
        f"failures: {failures}"
    )

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
