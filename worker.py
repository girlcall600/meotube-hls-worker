
import os
import sys
import time
import tempfile
import subprocess
from pathlib import Path
from urllib.parse import urlparse, unquote, quote

import requests

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SERVICE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
BUCKET = os.getenv("VIDEO_BUCKET", "MeoTube-videos")
TABLE = "videos"

# Supabase sb_secret_ key authentication
HEADERS = {
    "apikey": SERVICE_KEY,
}

DB = f"{SUPABASE_URL}/rest/v1/{TABLE}"
STORAGE = f"{SUPABASE_URL}/storage/v1"

PROFILES = [
    (360, 800000, 96000),
    (480, 1400000, 128000),
    (720, 2800000, 128000),
    (1080, 5000000, 192000),
]


def video_object_path(value):
    value = unquote(str(value)).strip()

    if value.startswith("http"):
        parsed = urlparse(value)

        if "/object/" not in parsed.path:
            raise ValueError("Unsupported Supabase Storage URL")

        path = parsed.path.split("/object/", 1)[1]
        parts = path.split("/")

        if parts[0] in ("public", "sign", "authenticated"):
            parts = parts[1:]

        if len(parts) < 2 or parts[0] != BUCKET:
            raise ValueError("Video bucket does not match")

        return "/".join(parts[1:])

    return value.lstrip("/")


def download_source(video_url, destination):
    path = video_object_path(video_url)
    encoded_path = quote(path, safe="/")

    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    response = requests.get(
        url,
        headers=HEADERS,
        stream=True,
        timeout=300
    )
    response.raise_for_status()

    with open(destination, "wb") as output:
        for chunk in response.iter_content(1024 * 1024):
            if chunk:
                output.write(chunk)

    if os.path.getsize(destination) == 0:
        raise RuntimeError("Downloaded video is empty")


def upload_file(local_file, storage_path):
    encoded_path = quote(storage_path, safe="/")
    url = f"{STORAGE}/object/{BUCKET}/{encoded_path}"

    headers = {
        **HEADERS,
        "Content-Type": (
            "application/vnd.apple.mpegurl"
            if local_file.endswith(".m3u8")
            else "video/mp2t"
        ),
        "x-upsert": "true",
    }

    with open(local_file, "rb") as source:
        response = requests.post(
            url,
            headers=headers,
            data=source,
            timeout=300
        )

    response.raise_for_status()


def update_video(video_id, values):
    response = requests.patch(
        DB,
        params={"id": f"eq.{video_id}"},
        headers={
            **HEADERS,
            "Prefer": "return=minimal"
        },
        json=values,
        timeout=60
    )
    response.raise_for_status()


def claim_video(video):
    response = requests.patch(
        DB,
        params={
            "id": f"eq.{video['id']}",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
        },
        headers={
            **HEADERS,
            "Prefer": "return=representation"
        },
        json={
            "hls_status": "processing",
            "hls_error": None
        },
        timeout=60
    )

    response.raise_for_status()
    return response.json()


def get_video_dimensions(source):
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            str(source)
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60
    )

    width, height = map(
        int,
        result.stdout.strip().split("x")
    )

    if width <= 0 or height <= 0:
        raise RuntimeError("Invalid video dimensions")

    return width, height


def transcode(source, output_dir, height, bandwidth, audio_rate):
    folder = output_dir / f"v{height}"
    folder.mkdir(parents=True, exist_ok=True)

    playlist = folder / "index.m3u8"

    scale = f"scale=-2:min({height}\\,ih)"

    command = [
        "ffmpeg",
        "-y",
        "-i", str(source),
        "-vf", scale,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-profile:v", "main",
        "-crf", "23",
        "-maxrate", str(bandwidth),
        "-bufsize", str(bandwidth * 2),
        "-c:a", "aac",
        "-b:a", str(audio_rate),
        "-ac", "2",
        "-ar", "44100",
        "-hls_time", "6",
        "-hls_playlist_type", "vod",
        "-hls_segment_filename",
        str(folder / "seg_%05d.ts"),
        "-f", "hls",
        str(playlist)
    ]

    subprocess.run(
        command,
        check=True,
        timeout=7200
    )

    if not playlist.exists():
        raise RuntimeError(
            f"{height}p playlist missing"
        )


def create_master(output_dir, source):
    source_width, source_height = get_video_dimensions(source)

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3"
    ]

    for height, bandwidth, audio_rate in PROFILES:
        playlist = output_dir / f"v{height}" / "index.m3u8"

        if not playlist.exists():
            continue

        actual_height = min(height, source_height)

        actual_width = max(
            2,
            int(
                source_width * actual_height / source_height
            ) // 2 * 2
        )

        lines.extend([
            (
                f"#EXT-X-STREAM-INF:"
                f"BANDWIDTH={bandwidth + audio_rate},"
                f"RESOLUTION={actual_width}x{actual_height}"
            ),
            f"v{height}/index.m3u8"
        ])

    master = output_dir / "index.m3u8"

    master.write_text(
        "\n".join(lines) + "\n",
        encoding="utf-8"
    )

    return master


def upload_hls(output_dir, prefix):
    for local_file in output_dir.rglob("*"):
        if local_file.is_file():
            relative = local_file.relative_to(
                output_dir
            ).as_posix()

            upload_file(
                str(local_file),
                f"{prefix}/{relative}"
            )


def process(video):
    video_id = video["id"]
    user_id = video["user_id"]

    prefix = f"hls/{user_id}/{video_id}"

    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)

        source = work / "source.mp4"
        output = work / "output"
        output.mkdir()

        download_source(
            video["video_url"],
            str(source)
        )

        for height, bandwidth, audio_rate in PROFILES:
            transcode(
                source,
                output,
                height,
                bandwidth,
                audio_rate
            )

        create_master(output, source)
        upload_hls(output, prefix)

        update_video(video_id, {
            "hls_status": "ready",
            "hls_master_path": f"{prefix}/index.m3u8",
            "hls_error": None,
            "hls_processed_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                time.gmtime()
            )
        })

    print(f"Completed video {video_id}")


def main():
    response = requests.get(
        DB,
        params={
            "select": "id,user_id,video_url,is_short,hls_status",
            "hls_status": "eq.queued",
            "is_short": "eq.false",
            "limit": "5",
            "order": "id.asc"
        },
        headers=HEADERS,
        timeout=60
    )

    response.raise_for_status()
    videos = response.json()

    if not videos:
        print("No queued videos.")
        return

    for video in videos:
        claimed = claim_video(video)

        if not claimed:
            print(
                f"Video {video['id']} already claimed."
            )
            continue

        try:
            process(video)

        except Exception as error:
            message = str(error)[:1000]

            print(
                f"Failed video {video['id']}: {message}",
                file=sys.stderr
            )

            try:
                update_video(video["id"], {
                    "hls_status": "failed",
                    "hls_error": message
                })

            except Exception as db_error:
                print(
                    f"Database update failed: {db_error}"
                )

    print("Worker run finished.")


if __name__ == "__main__":
    main()
