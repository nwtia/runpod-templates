# Krea2 startup checks

The public RunPod template `e3r05prvsi` uses `ghcr.io/nwtia/nwtia-runpod-krea2:latest`.

On first boot, HTTP port 3000 shows setup progress while the installer checks storage, installs the two custom-node packs into **ComfyUI's own Python environment**, and downloads the seven model files in `setup.lock.json`. Interrupted downloads resume. Files reach their final names only after exact size and SHA-256 verification. Node packs are pinned to the revisions in the manifest.

Every subsequent boot rechecks actual files; a leftover `.nwtia-krea2-ready` does not skip checks. After starting ComfyUI, `/object_info` must expose the required native/custom node types, including those inside the workflow subgraph, and the intended UNET/CLIP/VAE model names. Port 3000 keeps serving the preparation page during these checks. Once they pass, it serves ComfyUI on the next automatic refresh in the same tab.

If setup fails, an explicit diagnostic page replaces the canvas, with the failing stage and log paths. The GPU **remains billable**: stop the Pod while asking for help, after saving any output files. This bootstrap does not create, restart or terminate Pods, and contains no API key. A template/image update does not change existing customers' Pods.

- Logs: `/workspace/logs/nwtia-install.log`, `/workspace/logs/comfyui.log`
- Status: `/workspace/logs/nwtia-status.json`
- Stock workflows: `Krea2` and `NWTIA-Krea2-first-image` (existing saved copies are preserved)
- Interrupted/non-git custom-node folders are preserved outside `custom_nodes`, under `/workspace/nwtia-backups`, so they cannot be imported as duplicate plugins.
- `/opt/nwtia/install.sh` repairs files only; it does not open a second server. Restart **ComfyUI** after a manual repair. Do not repeatedly create or restart Pods to troubleshoot.

If an existing Pod reports an integrity failure for `krea2_turbo_4step_rank_64_lora.safetensors`, back up any files stored outside `/workspace`, then use **Edit Pod** to apply the corrected image. RunPod resets the container disk when applying an edit. Keep the existing workspace volume attached so the installer can reuse verified files. See [Manage Pods](https://docs.runpod.io/pods/manage-pods#update-a-pod).

## Verification without a GPU

```sh
python3 -m unittest discover -s krea2 -p 'test_*.py' -v
bash -n krea2/pre_start.sh krea2/install.sh
python3 krea2/verify_manifest.py
```

Tests use temporary directories and tiny local HTTP fixtures; they do not download model weights, install Python packages globally or rent a GPU. They cover failed downloads/imports, stale readiness, storage shortage, correct interpreter selection, corrupt/partial files, model discovery, subgraph types, saved workflows and the diagnostic page. Passing these checks is **not** proof of a new GPU generation or cold-boot timing.
The manifest check uses Hugging Face metadata to validate each pinned revision, file size and SHA-256 before publishing the image.
