"""Offline transport checks using real compressed bytes and synthetic BuildKit records."""

import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts.verify_outliner_stock_oci import verify, verify_image

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def archive(name, data):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as output:
        member = tarfile.TarInfo(name)
        member.size = len(data)
        output.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def layout(root, names, *, platforms=("amd64",), arch="amd64", wrong_diff=False, mtime=0):
    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    def add(media_type, data):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        (blobs / digest(raw)[7:]).write_bytes(raw)
        return {"mediaType": media_type, "size": len(raw), "digest": digest(raw)}

    (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    contents = [archive(name, b"file") for name in names]
    layers = [add("application/vnd.oci.image.layer.v1.tar+gzip", gzip.compress(data, mtime=mtime)) for data in contents]
    diff_ids = [digest(data) for data in contents]
    config = add("application/vnd.oci.image.config.v1+json", {"os": "linux", "architecture": arch, "rootfs": {"type": "layers", "diff_ids": diff_ids[::-1] if wrong_diff else diff_ids}})
    child = add(MANIFEST, {"schemaVersion": 2, "mediaType": MANIFEST, "layers": layers, "config": config})
    descriptors = [{**child, "platform": {"os": "linux", "architecture": platform}} for platform in platforms]
    index = add(INDEX, {"schemaVersion": 2, "mediaType": INDEX, "manifests": descriptors})
    (root / "index.json").write_text(json.dumps({"schemaVersion": 2, "mediaType": INDEX, "manifests": [index]}))
    return index, child["digest"]


class StockTransportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.op = Path(temp.name).resolve()
        self.base = self.op / "runtime"
        self.context = self.op / "context.tar"
        index, self.child = layout(self.base, ["one", "two"])
        self.runtime = "local-runtime@" + index["digest"]
        self.binding = f"docker.io/library/{self.runtime}=oci-layout://{self.base}@{self.child}"
        (self.op / "pinned-context.txt").write_text(self.binding + "\n")
        self.recipe = f"FROM {self.runtime} AS builder\nFROM {self.runtime}\n"
        self.context.write_bytes(archive("Dockerfile", self.recipe.encode()))
        source = {"uri": "http://buildkit-session/xyz", "digest": {"sha256": digest(self.context.read_bytes())[7:]}}
        material = {"uri": f"pkg:oci/local-runtime?digest={self.child}&platform=linux%2Famd64", "digest": {"sha256": self.child[7:]}}
        self.key = "context:" + self.runtime
        self.args = {self.key: "oci-layout://abc@" + self.child, "frontend.caps": "moby.buildkit.frontend.contexts+forward", "no-cache": ""}
        root = {"configSource": {**source, "path": "Dockerfile"}, "request": {"args": self.args}}
        params = {"frontend": "dockerfile.v0", "args": self.args, "root": root}
        invocation = {"configSource": {**source, "entryPoint": "Dockerfile"}, "parameters": params, "environment": {"platform": "linux/amd64"}}
        self.provenance = {"buildType": "https://mobyproject.org/buildkit@v1", "materials": [material, source], "invocation": invocation}

    def check_build(self, names=("one", "two", "stock"), mtime=0):
        index, child = layout(self.op / "stock", names, mtime=mtime)
        output = index["digest"]
        metadata = {"buildx.build.ref": "default/default/abc", "buildx.build.provenance": self.provenance, "containerimage.digest": output, "containerimage.descriptor": index}
        (self.op / "build-metadata.json").write_text(json.dumps(metadata))
        (self.op / "image.id").write_text(output)
        result = verify(self.runtime, self.base, self.context, self.op)
        self.assertEqual(result, f"Transport verified for {output} (linux/amd64 {child}). Qualification still required.")

    def test_pinned_transport(self):
        self.assertEqual(verify(self.runtime, self.base, self.context), self.binding)
        self.check_build()

    def test_tag_or_different_index(self):
        with self.assertRaisesRegex(ValueError, "untagged runtime"):
            verify(self.runtime.replace("@", ":latest@"), self.base, self.context)
        with self.assertRaisesRegex(ValueError, "Unexpected image index"):
            verify_image(self.base, digest(b"other index"))

    def test_platform_and_diff_ids(self):
        for options, error in [
            ({"platforms": ("amd64", "amd64")}, "exactly one"),
            ({"platforms": ("arm64",)}, "exactly one"),
            ({"arch": "arm64"}, "image platform"),
            ({"wrong_diff": True}, "diff ID mismatch"),
        ]:
            with self.subTest(options=options):
                index, _ = layout(self.base, ["one", "two"], **options)
                with self.assertRaisesRegex(ValueError, error):
                    verify_image(self.base, index["digest"])

    def test_corrupted_blob(self):
        path = self.base / "blobs" / "sha256" / self.child[7:]
        path.write_bytes(b"x" * path.stat().st_size)
        with self.assertRaisesRegex(ValueError, "Blob digest mismatch"):
            verify(self.runtime, self.base, self.context)

    def test_either_from_changed(self):
        for line in (0, 1):
            lines = self.recipe.splitlines()
            lines[line] = lines[line].replace(self.runtime, "local-runtime@" + self.child)
            self.context.write_bytes(archive("Dockerfile", "\n".join(lines).encode()))
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "Both stages"):
                self.check_build()

    def test_other_context_bytes(self):
        self.context.write_bytes(archive("Dockerfile", (self.recipe + "RUN true\n").encode()))
        with self.assertRaisesRegex(ValueError, "recipe or context"):
            self.check_build()

    def test_extra_or_substituted_input(self):
        for key, value, error in [
            ("context:builder", "docker-image://other:latest", "build arguments"),
            ("build-arg:OTHER", "yes", "build arguments"),
            (self.key, "docker-image://local-runtime:latest", "OCI binding"),
            (self.key, "oci-layout://abc@" + digest(b"other"), "OCI binding"),
        ]:
            original = self.args.copy()
            self.args[key] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, error):
                self.check_build()
            self.args.clear()
            self.args.update(original)

    def test_conflicting_root_request(self):
        self.provenance["invocation"]["parameters"]["root"]["request"]["args"] = {}
        with self.assertRaisesRegex(ValueError, "build arguments"):
            self.check_build()

    def test_extra_material(self):
        self.provenance["materials"].append({"uri": "pkg:oci/other"})
        with self.assertRaisesRegex(ValueError, "build materials"):
            self.check_build()

    def test_unrelated_truncated_or_recompressed_parent(self):
        for names, mtime in [(("one", "other", "stock"), 0), (("one", "two"), 0), (("one", "two", "stock"), 1)]:
            with self.subTest(names=names, mtime=mtime), self.assertRaisesRegex(ValueError, "parent prefix"):
                self.check_build(names, mtime)
