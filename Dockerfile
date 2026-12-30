FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt \
    && python -c "from imageio_ffmpeg import get_ffmpeg_exe; print(get_ffmpeg_exe())"
COPY --chmod=644 bot.py links.py media.py album_send.py instagram_post.py instagram_story.py post_download.py photo.py tiktok_post.py ./
USER 10001:10001
CMD ["python", "bot.py"]
