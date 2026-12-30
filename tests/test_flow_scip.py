import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codemap/scripts"))
from codemap_core.cli import build_parser, dispatch, run_line  # noqa: E402
from codemap_core.scip import symbol_name  # noqa: E402

CS = """namespace Feed;
public interface IPublisher { void Publish(string m); }
public interface IOther { void Publish(string m); }
public class KafkaPublisher : IPublisher
{
    public void Publish(string m) { Encoder.Encode(m); }
}
public class Unrelated : IOther
{
    public void Publish(string m) { }
}
public static class Encoder { public static void Encode(string m) { } }
public class Connector
{
    private readonly IPublisher _publisher;
    public event System.Action Closed;
    public void OnMessage(string m)
    {
        // Encoder.Encode(m) in a comment is not a call
        _publisher.Publish(m);
        File.Encode(m);
    }
    public void Stop() { Closed?.Invoke(); }
}
"""
RS = """pub trait Sink { fn emit(&mut self, x: u32); }
pub struct File2;
impl Sink for File2 { fn emit(&mut self, x: u32) { write_out(x); } }
fn write_out(x: u32) {}
pub struct Engine<S> { sink: S }
impl<S: Sink> Engine<S> {
    pub fn new(sink: S) -> Self { Engine { sink } }
    pub fn run(&mut self) { self.sink.emit(1); }
}
pub fn start() { Engine::new(File2).run(); }
"""


def _v(n):
    out = b""
    while n > 127:
        out += bytes([n & 127 | 128])
        n >>= 7
    return out + bytes([n])


def _f(num, val):
    return _v(num << 3) + _v(val) if isinstance(val, int) else _v(num << 3 | 2) + _v(len(val)) + val


def _occ(line, col, symbol, roles=0, modern=False):
    rng = _f(8, _f(1, line) + _f(2, col) + _f(3, col + 1)) if modern else _f(1, _v(line) + _v(col) + _v(col + 1))
    return _f(2, rng + _f(2, symbol.encode()) + _f(3, roles))


class FlowScip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "r"
        self.root.mkdir()
        (self.root / "Feed.cs").write_text(CS)
        (self.root / "lib.rs").write_text(RS)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.run_cmd("index")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cmd(self, *a):
        out, err = io.StringIO(), io.StringIO()
        args = build_parser().parse_args(["--repo", str(self.root), "--db", str(Path(self.tmp.name) / "i.db"), *a])
        self.rc = dispatch(args, out, err)
        return out.getvalue() + err.getvalue()

    def test_csharp_flow_through_injected_interface(self):
        t = self.run_cmd("flow", "Connector.OnMessage", "Encoder.Encode")
        self.assertIn("KafkaPublisher.Publish", t)
        self.assertIn("[dispatch", t)
        self.assertNotIn("Unrelated", t)
        self.assertIn("3 calls", t)  # not the comment, not File.Encode

    def test_exact_callers_cross_the_interface(self):
        t = self.run_cmd("callers", "KafkaPublisher.Publish")
        self.assertIn("Connector.OnMessage", t)
        self.assertNotIn("Connector.OnMessage", self.run_cmd("callers", "Unrelated.Publish"))

    def test_rust_generic_bound_and_constructed_receiver(self):
        t = self.run_cmd("flow", "start", "write_out")
        for s in ("Engine.run", "Sink.emit", "File2.emit"):
            self.assertIn(s, t)

    def test_broken_path_names_the_boundary(self):
        self.assertIn("event/delegate", self.run_cmd("flow", "Connector.Stop", "Encoder.Encode"))

    def test_scip_overrides_inference_and_expires(self):
        lines = CS.split("\n")
        enc, call = next(i for i, l in enumerate(lines) if "class Encoder" in l), next(i for i, l in enumerate(lines) if "File.Encode" in l)
        sym = "scip-dotnet nuget . . Feed/Encoder#Encode()."
        for modern in (False, True):
            doc = _f(1, b"Feed.cs") + _occ(enc, lines[enc].index("Encode(") , sym, 1, modern) + _occ(call, lines[call].index("Encode"), sym, 0, modern)
            p = Path(self.tmp.name) / "i.scip"
            p.write_bytes(_f(1, b"") + _f(2, doc))
            self.assertIn("1/1 files matched, 1 references", self.run_cmd("scip", str(p)))
        self.assertIn("[scip] Feed.Encoder.Encode", self.run_cmd("calls", "Connector.OnMessage"))
        (self.root / "Feed.cs").write_text("// moved\n" + CS)
        self.run_cmd("index")
        self.assertNotIn("[scip]", self.run_cmd("calls", "Connector.OnMessage"))
        self.assertIn("1 skipped", self.run_cmd("scip", str(p)))

    def test_callers_in_long_files_are_not_dropped(self):
        body = "\n".join(f"    public void M{i}() {{ Encoder.Encode(null); }}" for i in range(60))
        (self.root / "Many.cs").write_text("namespace Feed;\npublic class Many\n{\n" + body + "\n}\n")
        self.run_cmd("index")
        self.assertIn("callers of Encode (62)", self.run_cmd("callers", "Encode"))

    def test_malformed_scip_is_an_error_not_a_crash(self):
        p = Path(self.tmp.name) / "bad.scip"
        p.write_bytes(b"\x12\xff\xff\x03abc")
        self.assertIn("cannot import", self.run_cmd("scip", str(p)))
        self.assertEqual(self.rc, 2)

    def test_scip_refused_over_mcp(self):
        err = io.StringIO()
        self.assertEqual(run_line("scip /etc/passwd", io.StringIO(), err, restricted=True), 2)
        self.assertIn("not available", err.getvalue())

    def test_symbol_names(self):
        for s, n in (("rust-analyzer cargo x 1 a/impl#[Store][Sink]put().", "put"), ("s n p v A/B#`.ctor`(+1).", "B"),
                     ("s n p v A/B#", "B"), ("local 3", None), ("s n p v A/B#m().(x)", None)):
            self.assertEqual(symbol_name(s), n, s)


if __name__ == "__main__":
    unittest.main()
