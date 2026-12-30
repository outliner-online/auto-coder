"""Check the local OCI transport for the reviewed two-stage Outliner build, offline."""

import argparse
import gzip
import hashlib
import json
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
PLATFORM = {"os": "linux", "architecture": "amd64"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "Duplicate JSON key")
    return fields


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_fields)


def sha256(stream):
    return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Image:
    child: str
    layers: tuple[str, ...]
    diff_ids: tuple[str, ...]


def verify_image(layout: Path, expected: str) -> Image:
    """Follow a single Docker save index, including any BuildKit attestations."""
    require(layout.resolve(strict=True) == layout and layout.is_dir(), "Use an absolute, private layout without links")
    require(read_json(layout / "oci-layout") == {"imageLayoutVersion": "1.0.0"}, "Unsupported OCI layout")

    def blob(descriptor):
        digest = descriptor["digest"]
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest), "Invalid blob digest")
        path = layout / "blobs" / "sha256" / digest[7:]
        require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_size == descriptor["size"], "Invalid blob path or size")
        with path.open("rb") as stream:
            require(sha256(stream) == digest, "Blob digest mismatch")
        return path

    def document(path, media_type):
        data = read_json(path)
        require(data["schemaVersion"] == 2 and data["mediaType"] == media_type, "Unexpected OCI document")
        return data

    (entry,) = document(layout / "index.json", INDEX)["manifests"]
    require(entry["mediaType"] == INDEX and entry["digest"] == expected, "Unexpected image index")
    children = document(blob(entry), INDEX)["manifests"]
    native = [item for item in children if item["platform"] == PLATFORM]
    require(len(native) == 1, "Require exactly one linux/amd64 manifest")
    child = native[0]
    for item in children:
        require(item["mediaType"] == MANIFEST, "Unexpected child type")
        if item == child:
            continue
        # Only the attestation sidecars from a single-platform build are supported.
        require(item["platform"] == {"os": "unknown", "architecture": "unknown"}, "Unexpected platform")
        annotations = item["annotations"]
        require(annotations["vnd.docker.reference.type"] == "attestation-manifest" and annotations["vnd.docker.reference.digest"] == child["digest"], "Unexpected attestation")
        sidecar = document(blob(item), MANIFEST)
        blob(sidecar["config"])
        for layer in sidecar["layers"]:
            blob(layer)

    manifest = document(blob(child), MANIFEST)
    require(manifest["config"]["mediaType"] == "application/vnd.oci.image.config.v1+json", "Unexpected config type")
    config = read_json(blob(manifest["config"]))
    require(config["os"] == "linux" and config["architecture"] == "amd64" and "variant" not in config and config["rootfs"]["type"] == "layers", "Unexpected image platform or rootfs")
    layers = manifest["layers"]
    diff_ids = config["rootfs"]["diff_ids"]
    require(layers and len(layers) == len(diff_ids), "Incomplete layer chain")
    for layer, diff_id in zip(layers, diff_ids, strict=True):
        require(layer["mediaType"] == "application/vnd.oci.image.layer.v1.tar+gzip", "Expected gzip layer")
        with gzip.open(blob(layer)) as stream:
            require(sha256(stream) == diff_id, "Layer diff ID mismatch")
    return Image(child["digest"], tuple(layer["digest"] for layer in layers), tuple(diff_ids))


def verify_sources(metadata, runtime: str, child: str, context: Path):
    """BuildKit coalesces identical FROM sources and replaces local paths with session IDs."""
    provenance = metadata["buildx.build.provenance"]
    require(provenance["buildType"] == "https://mobyproject.org/buildkit@v1" and metadata["buildx.build.ref"].startswith("default/default/"), "Unexpected builder")
    invocation = provenance["invocation"]
    params = invocation["parameters"]
    require(params["frontend"] == "dockerfile.v0" and invocation["environment"]["platform"] == "linux/amd64", "Unexpected frontend or platform")
    args = params["args"]
    key = "context:" + runtime
    require(set(params) <= {"frontend", "args", "root", "compatibilityVersion"} and set(params["root"]) == {"configSource", "request"}, "Unexpected build parameters")
    require(set(args) == {key, "frontend.caps", "no-cache"} and params["root"]["request"] == {"args": args}, "Unexpected build arguments")
    require(args["frontend.caps"] == "moby.buildkit.frontend.contexts+forward" and args["no-cache"] == "" and re.fullmatch(r"oci-layout://[a-z0-9]+@" + child, args[key]), "Unexpected OCI binding")

    with context.open("rb") as stream:
        digest = {"sha256": sha256(stream)[7:]}
    uri = invocation["configSource"]["uri"]
    require(re.fullmatch(r"http://buildkit-session/[a-z0-9]+", uri), "Expected stdin context")
    source = {"uri": uri, "digest": digest}
    require(invocation["configSource"] == {**source, "entryPoint": "Dockerfile"} and params["root"]["configSource"] == {**source, "path": "Dockerfile"}, "Unexpected recipe or context")
    name = runtime.split("@")[0]
    base = {"uri": f"pkg:oci/{name}?digest={child}&platform=linux%2Famd64", "digest": {"sha256": child[7:]}}
    require(provenance["materials"] in ([base, source], [source, base]), "Unexpected build materials")


def verify(runtime: str, layout: Path, context: Path, receipts: Path | None = None) -> str:
    require(re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*@sha256:[a-f0-9]{64}", runtime), "Expected short untagged runtime pinned by index")
    require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(layout)), "Unsafe layout path")
    with tarfile.open(context, "r:") as archive:
        names = archive.getnames()
        require(len(names) == len(set(names)) and all(member.isfile() for member in archive), "Require unique regular context files")
        recipe = archive.getmember("Dockerfile")
        lines = archive.extractfile(recipe).read().decode().splitlines()
        require([line for line in lines if line.lstrip().upper().startswith("FROM")] == [f"FROM {runtime} AS builder", f"FROM {runtime}"], "Both stages must use the pinned runtime")
    parent = verify_image(layout, runtime.split("@")[1])
    binding = f"docker.io/library/{runtime}=oci-layout://{layout}@{parent.child}"
    if receipts is None:
        return binding

    require((receipts / "pinned-context.txt").read_text() == binding + "\n", "Unexpected recorded binding")
    metadata = read_json(receipts / "build-metadata.json")
    verify_sources(metadata, runtime, parent.child, context)
    output = metadata["containerimage.digest"]
    require(metadata["containerimage.descriptor"]["digest"] == output and (receipts / "image.id").read_text().strip() == output, "Stock output mismatch")
    stock = verify_image(receipts / "stock", output)
    count = len(parent.layers)
    require(len(stock.layers) > count and stock.layers[:count] == parent.layers and stock.diff_ids[:count] == parent.diff_ids, "Stock lacks the complete parent prefix")
    return f"Transport verified for {output} (linux/amd64 {stock.child}). Qualification still required."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-image", required=True)
    parser.add_argument("--layout", type=Path, required=True)
    parser.add_argument("--context-tar", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, help="Check the completed build and exported stock layout")
    args = parser.parse_args()
    try:
        print(verify(args.runtime_image, args.layout, args.context_tar, args.receipts))
    except (OSError, ValueError, TypeError, KeyError, EOFError, tarfile.TarError) as error:
        parser.error(str(error))
