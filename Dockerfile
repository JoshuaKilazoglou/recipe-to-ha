FROM python:3.12-alpine
WORKDIR /app
COPY recipe_to_ha/app.py .
ENV PORT=8099 DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8099
HEALTHCHECK CMD wget -qO- http://127.0.0.1:8099/health || exit 1
CMD ["python", "app.py"]
