# syntax=docker/dockerfile:1

FROM golang:1.25-alpine AS builder

WORKDIR /src

COPY go.mod go.sum ./
RUN go mod download

COPY cmd/ ./cmd/
COPY internal/ ./internal/

RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/skillrouter ./cmd/skillrouter

FROM alpine:3.21

RUN apk add --no-cache ca-certificates git python3 \
    && addgroup -S skillrouter \
    && adduser -S -G skillrouter -h /home/skillrouter skillrouter

WORKDIR /app

COPY --from=builder /out/skillrouter /usr/local/bin/skillrouter
COPY tools/skillctl.py /app/tools/skillctl.py
COPY examples /app/examples

RUN printf '#!/bin/sh\nexec python3 -B /app/tools/skillctl.py "$@"\n' > /usr/local/bin/skillctl \
    && for f in /app/examples/*/SKILL.md.example; do [ -f "$f" ] && mv "$f" "${f%.example}"; done \
    && chmod 0755 /usr/local/bin/skillrouter /usr/local/bin/skillctl /app/tools/skillctl.py \
    && chown -R skillrouter:skillrouter /app /home/skillrouter

ENV HOME=/home/skillrouter \
    PYTHONDONTWRITEBYTECODE=1 \
    SKILLROUTER_SKILLCTL=/app/tools/skillctl.py

USER skillrouter

ENTRYPOINT ["skillrouter"]
CMD ["--skills-dir", "/app/examples"]
