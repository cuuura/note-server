FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
# 뜻으로 찾기 모델(bge-m3 int8, MIT, 약 570MB). 소스보다 앞에 두어 코드만 바뀌면 이 층은 다시 받지 않는다
# 폴더를 먼저 만든다. ADD가 만들게 두면 폴더에도 644가 붙어 루트가 아닌 사용자(compose의 568)가 못 연다
RUN mkdir -p /opt/bge-m3
ADD --chmod=644 --checksum=sha256:a206e10e995aa2a833924bcd725ba5dd6c3425cd34bac3cf2b5677cd2a1c51d6 \
    https://huggingface.co/Xenova/bge-m3/resolve/4de13258303883538bd53b696b452bf8099f0858/onnx/model_int8.onnx /opt/bge-m3/model_int8.onnx
ADD --chmod=644 --checksum=sha256:6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790 \
    https://huggingface.co/Xenova/bge-m3/resolve/4de13258303883538bd53b696b452bf8099f0858/tokenizer.json /opt/bge-m3/tokenizer.json
ENV NOTE_EMBED_DIR=/opt/bge-m3
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
ARG UID=1000
RUN useradd -u ${UID} -m app && mkdir -p /data && chmod 0777 /data
USER app
ENV PATH="/app/.venv/bin:$PATH" HOME=/tmp
EXPOSE 8080
# 루트가 아닌 사용자로 모델을 실제로 읽어 본다. 안 되면 여기서 빌드가 실패한다
RUN python -c \
    "import os, pathlib; from note_server.core.semantic import BgeM3; assert BgeM3(pathlib.Path(os.environ['NOTE_EMBED_DIR']))('시험').shape == (1024,)"
# 지금 버전(커밋 앞 7자리). 관리 화면의 서버 상태와 배포 확인이 쓴다. 커밋마다 바뀌므로 맨 뒤에 둔다
ARG NOTE_BUILD=""
ENV NOTE_BUILD=${NOTE_BUILD}
HEALTHCHECK CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/.well-known/oauth-protected-resource/mcp' % os.environ.get('NOTE_PORT','8080'))" || exit 1
CMD ["note-server", "serve"]
