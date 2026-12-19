FROM python:3.13-slim
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.28
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable && groupadd --gid 10001 theoremgate && useradd --uid 10001 --gid theoremgate --create-home theoremgate && mkdir /data && chown theoremgate:theoremgate /data
ENV PATH="/app/.venv/bin:$PATH"
USER theoremgate
EXPOSE 8000
CMD ["theoremgate", "--config", "/etc/theoremgate/config.json", "serve", "--host", "0.0.0.0", "--port", "8000"]
