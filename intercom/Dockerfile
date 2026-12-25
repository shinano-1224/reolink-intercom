FROM golang:1.25-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY main.go signaling.go control.go snapshot.go ./
COPY web/index.html web/app.js web/style.css ./web/
RUN CGO_ENABLED=0 go build -trimpath -o /intercom .

FROM alpine:3.23
RUN set -eu; \
    set -o pipefail; \
    arch="$(apk --print-arch)"; \
    case "${arch}" in \
      x86_64) go2rtc_arch=amd64; go2rtc_sha256=1929e3f41bbb9dae76e0180a25271f019c66e291aef316e225fd044fbb51686c ;; \
      aarch64) go2rtc_arch=arm64; go2rtc_sha256=876cb62cd9140e8bb21db02b4539d44aed5b565bc24996cb94f8b9e87ea035f0 ;; \
      *) echo "Unsupported go2rtc architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    apk add --no-cache ca-certificates ffmpeg; \
    ffmpeg -hide_banner -demuxers | grep -E '^ *D +nut +'; \
    ffmpeg -hide_banner -decoders | grep -E '^ *A[^ ]* +aac +'; \
    ffmpeg -hide_banner -encoders | grep -E '^ *A[^ ]* +libopus +'; \
    apk add --no-cache --virtual .go2rtc-download curl; \
    curl -fsSL "https://github.com/AlexxIT/go2rtc/releases/download/v1.11.0/go2rtc_linux_${go2rtc_arch}" -o /usr/local/bin/go2rtc; \
    echo "${go2rtc_sha256}  /usr/local/bin/go2rtc" | sha256sum -c -; \
    chmod +x /usr/local/bin/go2rtc; \
    apk del .go2rtc-download
COPY THIRD_PARTY_NOTICES.txt /usr/share/doc/reolink-intercom/THIRD_PARTY_NOTICES.txt
COPY --from=build /intercom /usr/local/bin/intercom
CMD ["/usr/local/bin/intercom"]
