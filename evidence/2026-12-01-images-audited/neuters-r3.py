"""Round-3 neuters: apply one edit, run the named tests (expect RED), restore, rerun (GREEN)."""
import pathlib, subprocess, sys, os
W = pathlib.Path(os.environ["WT"])
PY = str(W / ".venv/bin/python")
CLS = "tests/test_images_route_one_row_class.py"
N = [
 ("R-B4r2-a drop encodable from route", "src/audittrace/routes/images.py",
  "if unreadable is None and not images_request.encodable(payload):", "if False:", CLS+"::TestB4r2CallerText"),
 ("R-B4r2-b upstream encode outside classified region", "src/audittrace/services/images/upstream.py",
  "    except (UnicodeError, ValueError, RecursionError):\n        raise ImagesError(\n            \"images_bad_request\",", "    except ZeroDivisionError:\n        raise ImagesError(\n            \"images_bad_request\",", CLS+"::TestUpstreamEncodeIsClassified"),
 ("R-B4r2-c drop revised-prompt encode check", "src/audittrace/services/images/response_digest.py",
  "        revised_prompt.encode(\"utf-8\")\n", "        pass\n", CLS+"::TestB4r2UpstreamText"),
 ("R-B4r2-d remove the last resort", "src/audittrace/routes/images.py",
  "        except Exception as exc:  # noqa: BLE001 - the route-level last resort, see _as_images_error", "        except ImagesError as exc:", CLS+"::TestLastResort"),
 ("R-B4r2-e last resort stores exception text", "src/audittrace/routes/images.py",
  "error_detail=f\"unclassified failure: {type(exc).__name__}\"", "error_detail=f\"unclassified failure: {exc}\"", CLS+"::TestLastResort"),
 ("R-B4r2-f success write outside the try (no failed row for a failing success write)", "src/audittrace/routes/images.py",
  "        except Exception as exc:  # noqa: BLE001 - the route-level last resort, see _as_images_error\n            error = _as_images_error(exc)",
  "        except Exception as exc:  # noqa: BLE001\n            if digest is not None:\n                raise\n            error = _as_images_error(exc)", CLS+"::TestLastResort::test_a_failing_success_row_write_leaves_a_failed_row_and_no_image"),
 ("R-A-r2-1 hygiene: drop the widened alternatives", "tests/test_images_evidence_hygiene.py",
  "@WIDENED@", "", "tests/test_images_evidence_hygiene.py"),
]
def run(t):
    r = subprocess.run([PY,"-m","pytest","-q","--no-cov","-p","no:randomly",t],cwd=W,env={**os.environ,"PYTHONPATH":str(W/"src")},capture_output=True,text=True)
    last = [l for l in r.stdout.splitlines() if " passed" in l or " failed" in l][-1]
    return r.returncode, last
bad = 0
for name, f, old, new, t in N:
    p = W/f; orig = p.read_text()
    if old == "@WIDENED@":  # the widened alternatives, located without spelling them here
        start = orig.index('    r"|~' + "/")
        old = orig[start : orig.index("\n)", start) + 1]
    assert old in orig, name
    p.write_text(orig.replace(old,new,1))
    try: rc1, l1 = run(t)
    finally: p.write_text(orig)
    rc2, l2 = run(t)
    ok = rc1 != 0 and rc2 == 0; bad += (not ok)
    print(f"{'OK ' if ok else 'BAD'} {name}: neutered -> {l1} | restored -> {l2}", flush=True)
sys.exit(bad)
