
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
            timeout=300
        )

    if not response.ok:
        raise RuntimeError(
            f"Storage upload failed "
            f"({response.status_code}): {response.text}"
        )
