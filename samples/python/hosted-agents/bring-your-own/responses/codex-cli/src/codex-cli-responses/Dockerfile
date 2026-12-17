FROM ghcr.io/astral-sh/uv:0.11.7 AS uv
FROM python:3.12-slim

# Codex CLI release and the SHA-256 of its Linux x86_64 tarball (from the GitHub release).
ARG CODEX_VERSION=0.172.0
ARG CODEX_SHA256=a2342a8f7f68f088be30620ccfe9cb84162c93a6b56177855961cda3ed6be392

ENV PYTHONNOUSERSITE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_CERTS=1 \
    PATH="/app/user_agent/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /bin/

# Download the Codex CLI binary, verify its checksum and install it to /usr/local/bin.
RUN python3 -c "import hashlib, io, os, sys, tarfile, urllib.request; \
url = 'https://github.com/openai/codex/releases/download/rust-v${CODEX_VERSION}/codex-x86_64-unknown-linux-musl.tar.gz'; \
data = urllib.request.urlopen(url).read(); \
digest = hashlib.sha256(data).hexdigest(); \
digest == '${CODEX_SHA256}' or sys.exit('Codex tarball checksum mismatch: ' + digest); \
tar = tarfile.open(fileobj=io.BytesIO(data)); \
member = next(m for m in tar.getmembers() if m.isfile()); \
open('/usr/local/bin/codex', 'wb').write(tar.extractfile(member).read()); \
os.chmod('/usr/local/bin/codex', 0o755)" \
    && codex --version

WORKDIR /app/user_agent
COPY pyproject.toml uv.lock uv.toml ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

EXPOSE 8088

# Precompile Python bytecode at build time so cold starts don't pay for it.
RUN PYTHONDONTWRITEBYTECODE= .venv/bin/python -m compileall -q $(.venv/bin/python -c "import sysconfig as s; print(s.get_paths()['stdlib'], s.get_paths()['purelib'])") || true; \
    PYTHONDONTWRITEBYTECODE= .venv/bin/python -m compileall -q -x '[.]venv' .

CMD ["/app/user_agent/.venv/bin/python", "main.py"]