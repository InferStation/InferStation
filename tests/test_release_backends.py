"""Radiance / Strata: upstream release images, mirrored and benchmarked once per release."""

import importlib.util
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "bench-batch.py"
SPEC = importlib.util.spec_from_file_location("bench_batch_release", SCRIPT)
assert SPEC and SPEC.loader
bench_batch = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bench_batch
SPEC.loader.exec_module(bench_batch)

REGISTRY = yaml.safe_load((ROOT / "bench" / "registry.yaml").read_text())


def release_runs() -> list[dict]:
    runs = bench_batch.expand_weekly_runs(REGISTRY["runs"])
    return [r for r in runs if r.get("backend") in bench_batch.RELEASE_BACKENDS]


class RegistryTests(unittest.TestCase):
    def test_release_runs_are_explicit_and_resolvable(self):
        runs = release_runs()
        self.assertEqual(
            sorted((r["host"], r["backend"]) for r in runs),
            [
                ("radeon-r9700-sh", "radiance"),
                ("radeon-r9700-sh", "strata"),
                ("ryzen-ai-max-395-03", "radiance"),
                ("ryzen-ai-max-395-03", "strata"),
            ],
        )
        for r in runs:
            host_cfg = dict(bench_batch.HOSTS[r["host"]], slug=r["host"])
            image = bench_batch.resolve_image(r, host_cfg, r["backend"], None)
            self.assertTrue(image.startswith("ghcr.io/inferstation/"), image)
            self.assertTrue(image.endswith(":latest"), image)
            self.assertIn(r["quant"], REGISTRY["models"][r["model"]]["quants"])

    def test_each_mirrored_image_has_a_profile_and_a_daily_line(self):
        daily = (ROOT / "dockerfiles" / "daily.sh").read_text()
        for r in release_runs():
            host_cfg = dict(bench_batch.HOSTS[r["host"]], slug=r["host"])
            profile = bench_batch.resolve_image(r, host_cfg, r["backend"], None).rsplit("/", 1)[-1].split(":")[0]
            meta = json.loads((ROOT / "dockerfiles" / profile / "meta.json").read_text())
            self.assertEqual(meta["kind"], "mirror")
            self.assertEqual(meta["registry"], f"ghcr.io/inferstation/{profile}")
            self.assertIn(f"mirror_release_pkg {profile} ", daily)

    def test_release_mirror_skips_an_already_mirrored_version(self):
        daily = (ROOT / "dockerfiles" / "daily.sh").read_text()
        body = daily.split("mirror_release_pkg() {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('docker manifest inspect "${registry}:${version}"', body)
        self.assertLess(body.index("docker manifest inspect"), body.index("build.sh"))
        self.assertNotIn("NIGHTLY", body)

    def test_result_files_and_engine_names_are_distinct(self):
        names = set()
        for r in release_runs():
            host_cfg = dict(bench_batch.HOSTS[r["host"]], slug=r["host"])
            bcfg = bench_batch.BACKENDS[r["backend"]]
            public = bench_batch.public_engine(r["backend"], bcfg, host_cfg)
            self.assertEqual(public["name"], {"radiance": "Radiance", "strata": "Strata"}[r["backend"]])
            for path in bench_batch.expected_serve_record_paths(r, host_cfg, bcfg, run_date="2026-12-11"):
                self.assertIn(f"-{r['backend']}-o128-serve.json", path.name)
                names.add(path.name)
        self.assertEqual(len(names), 16)


class ServerCommandTests(unittest.TestCase):
    def test_radiance_config_turns_drafting_off_and_passes_env(self):
        entry = {"env": {"RADIANCE_HC_WRITE_READ": "0"}}
        run_args, cmd = bench_batch.release_server_command(
            entry, {}, "radiance", port=18000, model_fn="m.rad", tp=1
        )
        self.assertEqual(run_args, "-e RADIANCE_HC_WRITE_READ=0 --entrypoint sh")
        inner = shlex.split(cmd)[2]
        config = yaml.safe_load(shlex.split(inner)[1])
        self.assertEqual(config["server"], {"host": "0.0.0.0", "port": 18000})
        model = config["models"]["inferstation-bench"]
        self.assertEqual(model["model"], "/models/m.rad")
        self.assertEqual(model["num-speculative-tokens"], 0)
        self.assertEqual(model["max-num-seqs"], 32)
        self.assertTrue(inner.endswith("exec radiance --config /tmp/radiance.yaml"))

    def test_strata_env_uses_local_model_and_drafting_off(self):
        qdef = {"strata": {"family": "qwen4-35b-a3b", "model": "UD-Q4_K_XL"}}
        run_args, cmd = bench_batch.release_server_command({}, qdef, "strata", port=18001, model_fn="x.gguf", tp=1)
        env = dict(item.split("=", 1) for item in shlex.split(run_args) if item != "-e")
        self.assertEqual(env["MODEL_PATH"], "/models")
        self.assertEqual(env["FAMILY"], "qwen4-35b-a3b")
        self.assertEqual(env["MODEL"], "UD-Q4_K_XL")
        self.assertEqual(env["PORT"], "18001")
        self.assertEqual(env["DRAFTING"], "off")
        self.assertIn("DRAFTING=off", cmd)

    def test_strata_needs_family_and_model(self):
        with self.assertRaises(RuntimeError):
            bench_batch.release_server_command({}, {}, "strata", port=1, model_fn="x", tp=1)


class LaunchGroupTests(unittest.TestCase):
    """The Radiance image has no /etc/group, so Docker cannot look up `video` there."""

    @staticmethod
    def host_group(name):
        return mock.Mock(gr_gid={"video": 44, "render": 992}[name])

    def test_group_names_become_the_hosts_numbers(self):
        with mock.patch.object(bench_batch.grp, "getgrnam", side_effect=self.host_group):
            self.assertEqual(
                bench_batch.numeric_groups("--device=/dev/kfd --group-add video --init"),
                "--device=/dev/kfd --group-add 44 --init",
            )
            self.assertEqual(bench_batch.numeric_groups("--group-add 992"), "--group-add 992")
            self.assertEqual(bench_batch.numeric_groups("--group-add nosuch"), "--group-add nosuch")

    def test_release_containers_start_with_numeric_groups(self):
        commands = []

        def sh(command, **kwargs):
            commands.append(command)
            return ""

        stop = RuntimeError("stop after the launch")
        with mock.patch.object(bench_batch.grp, "getgrnam", side_effect=self.host_group), \
                mock.patch.object(bench_batch, "sh", side_effect=sh), \
                mock.patch.object(bench_batch, "apply_gpu_device", side_effect=lambda extra, host, tp: extra), \
                mock.patch.object(bench_batch, "require_idle_gpus"), \
                mock.patch.object(bench_batch, "ensure_model", return_value="/models-root/m"), \
                mock.patch.object(bench_batch, "host_readlink", side_effect=lambda path: path), \
                mock.patch.object(bench_batch, "ensure_image", return_value="1.0"), \
                mock.patch.object(bench_batch, "image_digest", return_value="sha256:x"), \
                mock.patch.object(bench_batch, "wait_generation", side_effect=stop), \
                mock.patch.object(bench_batch.subprocess, "run", return_value=mock.Mock(stdout="", stderr="")), \
                mock.patch.object(bench_batch, "remove_container"):
            for run in release_runs():
                commands.clear()
                with self.assertRaises(RuntimeError) as raised:
                    bench_batch.run_one_release(run, REGISTRY["models"], None)
                self.assertIs(raised.exception, stop)
                launch = [c for c in commands if " run -d " in c]
                self.assertEqual(len(launch), 1)
                self.assertIn("--group-add 44 ", launch[0])
                self.assertNotRegex(launch[0], "--group-add (video|render)")
                if run["backend"] == "radiance":  # its image does not run as root
                    self.assertIn("--group-add 992 ", launch[0])


class ReleaseSkipTests(unittest.TestCase):
    ENTRY = {"host": "ryzen-ai-max-395-03", "model": "qwen4-35b-a3b", "quant": "IQ4R-V4",
             "backend": "radiance", "npls": [1, 4]}

    def _record(self, repo: Path, date: str, name: str, digest: str, ok: bool = True) -> None:
        path = repo / "data" / "runs" / date / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "usability_tag": "ok" if ok else "failed",
            "decode_toks_per_s": 10.0,
            "image_digest": digest,
            "raw_llamabench": [{"failed": 0, "completed": 8}],
        }))

    def _check(self, repo: Path, digest: str, entry: dict | None = None) -> bool:
        with mock.patch.object(bench_batch, "REPO", repo), \
                mock.patch.object(bench_batch, "ensure_image", return_value="2.8.0") as pull, \
                mock.patch.object(bench_batch, "image_digest", return_value=digest):
            result = bench_batch.release_already_benchmarked(entry or self.ENTRY, None)
        self.pulls = pull.call_count
        return result

    def test_same_release_is_skipped_and_a_new_one_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = "ryzen-ai-max-395-03-qwen4-35b-a3b-IQ4R-V4"
            self._record(repo, "2026-12-11", f"{base}-radiance-o128-serve.json", "sha256:old")
            self.assertFalse(self._check(repo, "sha256:old"))  # bs4 record is still missing
            self._record(repo, "2026-12-11", f"{base}-bs4-radiance-o128-serve.json", "sha256:old")
            self.assertTrue(self._check(repo, "sha256:old"))
            self.assertFalse(self._check(repo, "sha256:new"))

    def test_failed_record_does_not_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = "ryzen-ai-max-395-03-qwen4-35b-a3b-IQ4R-V4"
            self._record(repo, "2026-12-11", f"{base}-radiance-o128-serve.json", "sha256:old")
            self._record(repo, "2026-12-11", f"{base}-bs4-radiance-o128-serve.json", "sha256:old", ok=False)
            self.assertFalse(self._check(repo, "sha256:old"))

    def test_other_backends_are_never_release_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = {"host": "ryzen-ai-max-395-03", "model": "qwen4-35b-a3b", "quant": "Q8_0", "backend": "rocm"}
            self.assertFalse(self._check(Path(tmp), "sha256:old", entry))
            self.assertEqual(self.pulls, 0)

    def test_force_env_reruns(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            base = "ryzen-ai-max-395-03-qwen4-35b-a3b-IQ4R-V4"
            for suffix in ("", "-bs4"):
                self._record(repo, "2026-12-11", f"{base}{suffix}-radiance-o128-serve.json", "sha256:old")
            with mock.patch.dict(bench_batch.os.environ, {"BENCH_FORCE_RELEASE_RERUN": "1"}):
                self.assertFalse(self._check(repo, "sha256:old"))


if __name__ == "__main__":
    unittest.main()
