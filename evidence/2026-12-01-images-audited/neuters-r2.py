import subprocess, sys, shutil, os
W = os.getcwd()
def run(tests):
    r = subprocess.run([".venv/bin/python","-m","pytest","-q","--no-cov","-p","no:cacheprovider",*tests],
        env={**os.environ,"PYTHONPATH":f"{W}/src:{W}"},capture_output=True,text=True)
    tail=[l for l in r.stdout.splitlines() if " passed" in l or " failed" in l]
    return r.returncode, (tail[-1] if tail else r.stdout[-200:])
CASES = [
 ("R-B4a catch only ValueError on the caller body","src/audittrace/routes/images.py",
  "            except Exception:  # noqa: BLE001","            except ValueError:  # noqa: BLE001",
  ["tests/test_images_route.py::TestB4ACraftedBodyStillLeavesOneRow::test_a_deeply_nested_caller_body_is_a_400"]),
 ("R-B4b catch only ValueError on the upstream body","src/audittrace/services/images/response_digest.py",
  "    except Exception:  # noqa: BLE001","    except ValueError:  # noqa: BLE001",
  ["tests/test_images_route.py::TestB4ACraftedBodyStillLeavesOneRow::test_a_deeply_nested_upstream_body_is_a_502"]),
 ("R-B5a inbound refusal without route=images","bff/app.py",
  "                cause=exc,\n                route=\"images\",\n            )\n        assert token is not None  # validate_inbound_token",
  "                cause=exc,\n                route=\"chat\",\n            )\n        assert token is not None  # validate_inbound_token",
  ["tests/bff/test_images_route.py::TestACC2cEveryRefusalOnTheImageRoute::test_the_inbound_token_seam_names_the_image_route"]),
 ("R-B5b refuse() gets the chat default back","bff/chat_refusals.py",
  "    route: RouteName,\n) -> JSONResponse:","    route: RouteName = \"chat\",\n) -> JSONResponse:",
  ["tests/bff/test_images_route.py::TestTheRouteIsNeverDefaulted::test_refuse_requires_a_route"]),
 ("R-A4 non-2xx body not truncated","src/audittrace/services/images/upstream.py",
  "chunks.append(chunk[: len(chunk) - (total - limit)])","chunks.append(chunk)",
  ["tests/test_images_route.py::TestA4ANonSuccessBodyIsTruncatedAtTheReadLimit"]),
 ("R-B2a a home path in a tracked evidence file","evidence/2026-12-01-images-audited/o3-measured.txt",
  "<worktree>","/hom" + "e/someone/work/x",
  ["tests/test_images_evidence_hygiene.py::test_the_committed_evidence_names_no_private_path"]),
 ("R-B2b the home shape dropped from the pattern","tests/test_images_evidence_hygiene.py",
  'r"/hom' + 'e/[A-Za-z0-9_.-]+|', 'r"',
  ["tests/test_images_evidence_hygiene.py::test_each_private_shape_is_flagged"]),
]
bad=0
for name,path,old,new,tests in CASES:
    orig=open(path).read()
    assert old in orig, (name,"pattern missing")
    open(path,"w").write(orig.replace(old,new,1))
    try: rc,msg=run(tests)
    finally: open(path,"w").write(orig)
    rc2,msg2=run(tests)
    ok = rc!=0 and rc2==0
    bad += 0 if ok else 1
    print(f"{'OK ' if ok else 'BAD'} {name}: neutered -> {msg}; restored -> {msg2}")
sys.exit(bad)
