FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && install -d -o nobody -g nogroup /data
COPY device_tools device_tools
USER nobody
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 LISTEN_HOST=0.0.0.0
VOLUME /data
EXPOSE 8770 8771 8772 8773
HEALTHCHECK --interval=30s --timeout=4s --start-period=5s --start-interval=1s CMD python -c "from urllib.request import urlopen as u; [u(f'http://127.0.0.1:{p}/health', timeout=2) for p in (8770, 8771, 8772)]"
ENTRYPOINT ["python", "-m", "device_tools"]
CMD ["serve"]
