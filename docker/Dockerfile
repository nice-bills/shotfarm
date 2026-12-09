# Nosana's ComfyUI image with a newer ComfyUI, for MiniMaxH3AddGuide
# (added in ComfyUI v0.34.0; nosana/comfyui:2.0.11 runs v0.33.3).
# Same Python, CUDA and torch as the base; only the ComfyUI source moves forward.
FROM nosana/comfyui:2.0.11

ARG COMFYUI_VERSION=v0.47.0
LABEL org.opencontainers.image.source="https://github.com/nice-bills/shotfarm" \
      org.opencontainers.image.description="nosana/comfyui:2.0.11 with ComfyUI ${COMFYUI_VERSION} (MiniMaxH3AddGuide) for ShotFarm" \
      org.opencontainers.image.licenses="GPL-3.0"

WORKDIR /comfyui
RUN git fetch --depth 1 origin tag ${COMFYUI_VERSION} \
 && git checkout -f ${COMFYUI_VERSION} \
 && pip install --no-cache-dir --disable-pip-version-check --break-system-packages -r requirements.txt \
 && grep -q "class MiniMaxH3AddGuide" comfy_extras/nodes_minimax_h3.py \
 && rm -rf custom_nodes/ComfyUI-Manager
# ComfyUI-Manager is dropped: ShotFarm never uses it, and at start-up it tries to
# pip-install GitPython, which fails and only slows a billed node down.

EXPOSE 8188
CMD ["python", "main.py", "--listen", "0.0.0.0", "--port", "8188", "--enable-cors-header"]
