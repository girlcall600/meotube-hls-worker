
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
# MeoTube HLS Worker - Restricted Test Mode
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

# This worker is intentionally restricted to this one test video.
EXPECTED_TEST_VIDEO_ID = "3f6650ba-b16d-49b9-bf0a-1471113a128a"
TEST_VIDEO_ID = os.environ.get("TEST_VIDEO_ID", "").strip()

if not SUPABASE_KEY:
    raise RuntimeError(
        "Missing GitHub Secret: SUPABASE_SERVICE_ROLE_KEY"
    )

if not SUPABASE_URL:
    raise RuntimeError("Missing SUPABASE_URL")

if TEST_VIDEO_ID != EXPECTED_TEST_VIDEO_ID:
    raise RuntimeError(
        "Safety stop: TEST_VIDEO_ID is missing or does not match "
        "the approved test video. No videos were processed."
    )

if not re.fullmatch(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
    TEST_VIDEO_ID,
):
    raise RuntimeError("TEST_VIDEO_ID is not a valid UUID.")

API = f"{SUPABASE_URL}/rest/v1"
STORAGE = f"{SUPABASE_URL}/storage/v1"

HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
}

DB_HEADERS = {
    **HEADERS,
    "Content-Type": "application/json",
}

PROFILES = [
    {
        "height": 360,
        "bitrate": "800k",
        "maxrate": "900k",
        "bufsize": "1200k",
        "bandwidth": 1000000,
    },
    {
        "height": 480,
        "bitrate": "1400k",
        "maxrate": "1600k",
        "bufsize": "2400k",
        "bandwidth": 1800000,
    },
    {
        "height": 720,
        "bitrate": "2800k",
        "maxrate": "3200k",
        "bufsize": "4800k",
        "bandwidth": 3500000,
    },
    {
        "height": 1080,
        "bitrate": "5000k",
        "maxrate": "5500k",
        "bufsize": "7500k",
        "bandwidth": 6000000,
    },
]


def log(message):
    print(f"[MeoTube HLS TEST] {message}", flush=True)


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
            f"{response.text[:2000]}"
        )


def get_queued_test_video():
    log("Checking only the approved test video...")

    response = requests.get(
        db_url(),
        headers=HEADERS,
        params={
            "select": (
                "id,title,video_url,hls_status,is_short,"
                "status,moderation_status,copyright_status"
            ),
            "id": f"eq.{TEST_VIDEO_ID}",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
            "status": "eq.approved",
            "moderation_status": "eq.clear",
            "copyright_status": "eq.clear",
            "limit": "1",
        },
        timeout=60,
    )

    if not response.ok:
        raise RuntimeError(
            f"Test video query failed ({response.status_code}): "
            f"{response.text[:2000]}"
        )

    videos = response.json()

    if not videos:
        log(
            "Test video is not queued and approved. "
            "No video was changed or processed."
        )
        return None

    video = videos[0]

    if video.get("id") != EXPECTED_TEST_VIDEO_ID:
        raise RuntimeError("Safety stop: unexpected video ID.")

    if video.get("is_short") is not False:
        raise RuntimeError("Safety stop: Shorts are not supported.")

    if video.get("status") != "approved":
        raise RuntimeError("Safety stop: video is not approved.")

    if video.get("moderation_status") != "clear":
        raise RuntimeError("Safety stop: moderation is not clear.")

    if video.get("copyright_status") != "clear":
        raise RuntimeError("Safety stop: copyright status is not clear.")

    log("The exact approved test video is queued.")
    return video


def claim_video(video_id):
    """Atomically claim only the approved test video."""

    if video_id != EXPECTED_TEST_VIDEO_ID:
        raise RuntimeError("Safety stop: refusing an unknown video ID.")

    response = requests.patch(
        db_url(),
        headers={
            **DB_HEADERS,
            "Prefer": "return=representation",
        },
        params={
            "id": f"eq.{EXPECTED_TEST_VIDEO_ID}",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
            "status": "eq.approved",
            "moderation_status": "eq.clear",
            "copyright_status": "eq.clear",
        },
        json={
            "hls_status": "processing",
            "hls_error": None,
        },
        timeout=60,
    )

    if not response.ok:
        raise RuntimeError(
            f"Could not claim test video ({response.status_code}): "
            f"{response.text[:2000]}"
        )

    rows = response.json()
    return bool(rows)


def get_storage_object_path(video_url):
    """Resolve a source object path inside the configured bucket."""

    value = str(video_url or "").strip()

    if not value:
        raise RuntimeError("The video_url field is empty.")

    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        configured_host = urlparse(SUPABASE_URL).netloc

        if parsed.netloc != configured_host:
            raise RuntimeError(
                "Safety stop: source URL is not from this Supabase project."
            )

        path = unquote(parsed.path)

        patterns = [
            f"/storage/v1/object/public/{BUCKET}/",
            f"/storage/v1/object/sign/{BUCKET}/",
            f"/storage/v1/object/authenticated/{BUCKET}/",
            f"/storage/v1/object/{BUCKET}/",
        ]

        for marker in patterns:
            if marker in path:
                object_path = path.split(marker, 1)[1].lstrip("/")
                if not object_path or ".." in Path(object_path).parts:
                    raise RuntimeError("Invalid source Storage path.")
                return object_path

        raise RuntimeError(
            "The video URL does not point to the configured "
            f"Storage bucket: {BUCKET}"
        )

    object_path = unquote(value).lstrip("/")

    if object_path.startswith(f"{BUCKET}/"):
        object_path = object_path[len(BUCKET) + 1:]

    if not object_path or ".." in Path(object_path).parts:
        raise RuntimeError("Invalid source Storage path.")

    return object_path


def download_original(video_url, destination):
    object_path = get_storage_object_path(video_url)
    encoded_path = quote(object_path, safe="/")
    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    log("Downloading the test video's source file...")

    total = 0

    with requests.get(
        url,
        headers=HEADERS,
        stream=True,
        timeout=(30, 300),
    ) as response:

        if not response.ok:
            raise RuntimeError(
                f"Original video download failed "
                f"({response.status_code}): {response.text[:1000]}"
            )

        with open(destination, "wb") as output:
            for chunk in response.iter_content(
                chunk_size=1024 * 1024
            ):
                if chunk:
                    output.write(chunk)
                    total += len(chunk)

    if total == 0:
        raise RuntimeError("Downloaded video file is empty.")

    log(f"Source download complete: {total / (1024 * 1024):.2f} MB")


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
            f"FFprobe failed: {result.stderr[-2000:]}"
        )

    match = re.search(r"(\d+)x(\d+)", result.stdout.strip())

    if not match:
        raise RuntimeError(
            "Could not read video dimensions or find a video stream."
        )

    width = int(match.group(1))
    height = int(match.group(2))

    if width < 2 or height < 2:
        raise RuntimeError("Invalid source video dimensions.")

    log(f"Source dimensions: {width}x{height}")
    return width, height


def get_profiles(source_height):
    """Avoid duplicate or upscaled renditions."""

    available = [
        profile for profile in PROFILES
        if profile["height"] <= source_height
    ]

    if available:
        return available

    # For a source smaller than 360p, create one source-sized rendition.
    target_height = max(2, source_height - (source_height % 2))

    return [{
        "height": target_height,
        "bitrate": "400k",
        "maxrate": "500k",
        "bufsize": "800k",
        "bandwidth": 500000,
    }]


def encode_variant(
    source_file,
    output_dir,
    profile,
):
    target_height = profile["height"]
    name = f"{target_height}p"

    variant_dir = output_dir / name
    variant_dir.mkdir(parents=True, exist_ok=True)

    playlist = variant_dir / "index.m3u8"
    segment_pattern = variant_dir / "segment_%05d.ts"

    scale_filter = f"scale=-2:{target_height}"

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
        capture_output=True,
        text=True,
        timeout=7200,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"FFmpeg encoding failed for {name}: "
            f"{result.stderr[-2500:]}"
        )

    if not playlist.is_file() or playlist.stat().st_size == 0:
        raise RuntimeError(f"{name} playlist was not created.")

    segments = list(variant_dir.glob("*.ts"))

    if not segments:
        raise RuntimeError(f"No HLS segments were created for {name}.")

    log(f"{name} complete: {len(segments)} segment(s).")

    return name, profile["bandwidth"]


def validate_playlists(output_dir):
    """Ensure every non-comment playlist reference exists locally."""

    playlists = list(output_dir.rglob("*.m3u8"))

    if not playlists:
        raise RuntimeError("No HLS playlists were generated.")

    for playlist in playlists:
        content = playlist.read_text(encoding="utf-8")

        if "#EXTM3U" not in content:
            raise RuntimeError(
                f"Invalid HLS playlist: {playlist.name}"
            )

        for line in content.splitlines():
            reference = line.strip()

            if not reference or reference.startswith("#"):
                continue

            if "://" in reference or reference.startswith("/"):
                raise RuntimeError(
                    "External or absolute playlist references are not allowed."
                )

            target = (playlist.parent / reference).resolve()

            if not target.is_relative_to(output_dir.resolve()):
                raise RuntimeError("Playlist reference escapes output folder.")

            if not target.is_file() or target.stat().st_size == 0:
                raise RuntimeError(
                    f"Playlist references a missing file: {reference}"
                )

    log("Playlist references validated.")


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

    if local_file.suffix == ".m3u8":
        content_type = "application/vnd.apple.mpegurl"
    elif local_file.suffix == ".ts":
        content_type = "video/mp2t"
    else:
        content_type = "application/octet-stream"

    headers = {
        **HEADERS,
        "Content-Type": content_type,
        "x-upsert": "false",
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
            f"Storage upload failed ({response.status_code}). "
            f"Existing objects will not be overwritten. "
            f"Response: {response.text[:1000]}"
        )


def verify_uploaded_file(storage_path):
    """Read the first available bytes to verify the stored object."""

    encoded_path = quote(storage_path, safe="/")
    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    with requests.get(
        url,
        headers=HEADERS,
        stream=True,
        timeout=(30, 120),
    ) as response:

        if not response.ok:
            raise RuntimeError(
                f"Storage verification failed ({response.status_code}) "
                f"for {storage_path}."
            )

        first_chunk = next(
            response.iter_content(chunk_size=1),
            b"",
        )

        if not first_chunk:
            raise RuntimeError(
                f"Uploaded Storage object is empty: {storage_path}"
            )


def upload_hls_folder(output_dir, video_id, run_folder):
    base_path = f"hls/{video_id}/{run_folder}"

    files = [
        path for path in output_dir.rglob("*")
        if path.is_file()
    ]

    # Upload segments first, variant playlists next, master playlist last.
    files.sort(
        key=lambda path: (
            path.name == "master.m3u8",
            path.suffix == ".m3u8",
            path.as_posix(),
        )
    )

    if not files:
        raise RuntimeError("There are no HLS files to upload.")

    uploaded_paths = []

    log(f"Uploading {len(files)} files to a new test-only folder...")

    for index, local_file in enumerate(files, start=1):
        relative_path = local_file.relative_to(output_dir).as_posix()
        storage_path = f"{base_path}/{relative_path}"

        upload_file(local_file, storage_path)
        uploaded_paths.append(storage_path)

        log(f"Uploaded {index}/{len(files)} files.")

    log("Verifying uploaded HLS objects...")

    for index, storage_path in enumerate(uploaded_paths, start=1):
        verify_uploaded_file(storage_path)

        if index == 1 or index == len(uploaded_paths):
            log(f"Verified {index}/{len(uploaded_paths)} files.")

    master_path = f"{base_path}/master.m3u8"

    if master_path not in uploaded_paths:
        raise RuntimeError("Master playlist was not uploaded.")

    return master_path


def make_run_folder():
    run_id = os.environ.get("GITHUB_RUN_ID", "").strip()
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1").strip()

    if not run_id:
        run_id = f"manual-{time.time_ns()}"

    safe_run_id = re.sub(r"[^A-Za-z0-9_-]", "-", run_id)
    safe_attempt = re.sub(r"[^A-Za-z0-9_-]", "-", attempt)

    return f"test-{safe_run_id}-{safe_attempt}"


def process_video(video):
    video_id = video["id"]

    if video_id != EXPECTED_TEST_VIDEO_ID:
        raise RuntimeError("Safety stop: refusing to process this video.")

    log("----------------------------------------")
    log("Starting the approved MeoTube test video.")
    log(f"Test video ID: {video_id}")

    if not claim_video(video_id):
        log("Test video was not claimable. Nothing was processed.")
        return

    try:
        run_folder = make_run_folder()

        with tempfile.TemporaryDirectory(
            prefix="meotube_hls_test_"
        ) as temp:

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

            for profile in get_profiles(source_height):
                variants.append(
                    encode_variant(
                        source_file,
                        output_dir,
                        profile,
                    )
                )

            if not variants:
                raise RuntimeError("No HLS variants were generated.")

            create_master_playlist(output_dir, variants)
            validate_playlists(output_dir)

            master_path = upload_hls_folder(
                output_dir,
                video_id,
                run_folder,
            )

            # Mark ready only after upload and remote verification succeed.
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

            log("SUCCESS: Test video HLS processing completed.")
            log(f"Master playlist: {master_path}")

    except Exception as error:
        error_message = str(error)[:3000]
        log(f"TEST FAILED: {error_message}")

        try:
            update_video(
                video_id,
                {
                    "hls_status": "failed",
                    "hls_error": error_message,
                },
            )
            log("Test video status updated to failed.")
        except Exception as update_error:
            log(
                "Could not update test video failure status: "
                f"{update_error}"
            )

        raise


def main():
    log("MeoTube restricted HLS test worker starting.")
    log(f"Supabase project: {SUPABASE_URL}")
    log(f"Private bucket: {BUCKET}")
    log(f"Allowed test video: {EXPECTED_TEST_VIDEO_ID}")

    check_tools()

    video = get_queued_test_video()

    if video is None:
        log("Safe stop: no eligible queued test video.")
        return

    try:
        process_video(video)
    except Exception as error:
        log(f"Test processing error: {error}")
        sys.exit(1)

    log("Restricted test worker finished.")


if __name__ == "__main__":
    main()
