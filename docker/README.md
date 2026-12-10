# boostplugins in Docker

Two images are planned:

1. **Proxy only (this `Dockerfile`)** — the boostplugins OpenAI-compatible proxy; you bring
   your own upstream model server (LM Studio, vLLM, Ollama, …). Small, pure-Python.
2. **Full bundle** (`Dockerfile.full`, when ready) — a Linux model server + a GGUF build of a
   model + the proxy, so one container answers with the capability boost out of the box.
   > Note: the MLX model (`gemma4-e4b-unlock-mlx`) runs only on Apple Silicon and **cannot**
   > go in a Linux container. The full image uses a GGUF conversion, verified to keep the
   > "unlock" before shipping.

## Proxy image

Pull the published multi-arch image (linux/amd64 + linux/arm64):

```bash
docker pull xuxuclassmate/boostplugins:0.1.1   # or :latest
docker run --rm -p 1235:1235 \
  -e LMS_URL=http://host.docker.internal:1234 \
  --add-host=host.docker.internal:host-gateway \
  xuxuclassmate/boostplugins:0.1.1
```

Or build it yourself:

```bash
# build
docker build -t boostplugins:0.1.1 -f docker/Dockerfile .

# run — point it at your model server on the host
docker run --rm -p 1235:1235 \
  -e LMS_URL=http://host.docker.internal:1234 \
  --add-host=host.docker.internal:host-gateway \
  boostplugins:0.1.1

# use — any OpenAI client, model name "<model>@<strategy>"
#   strategies: auto / math / code / check / cot / sc5 / verify / think
```

### Environment

| Var | Default | Meaning |
|---|---|---|
| `BOOST_HOST` | `0.0.0.0` (in image) | bind address |
| `BOOST_PORT` | `1235` | listen port |
| `LMS_URL` | `http://host.docker.internal:1234` | upstream OpenAI server |
| `BOOST_STRATEGIES` | `auto,math,code,check,cot,sc5,think` | virtual models to list |
| `BOOST_PARALLEL` | `4` | concurrent upstream calls |

### Security

`math` and `code` run model-written Python in a sandbox. Inside a Linux container there is
**no** macOS `sandbox-exec` OS fence — the guard is the static AST allowlist + `python -I` +
resource limits, plus the container's own isolation. Do not expose the proxy to an untrusted
network without your own authenticated gateway in front. See the repo's `SECURITY.md`.
