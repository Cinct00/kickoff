import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/codemap/scripts"))
from codemap_core.cli import build_parser, dispatch, run_line  # noqa: E402
from codemap_core.explore import _stem  # noqa: E402

FILES = {
    "src/IQuotes.cs": "namespace App;\npublic interface IQuotes\n{\n    decimal Latest(string s);\n}\npublic interface IClock { long Now(); }\n",
    "src/LiveQuotes.cs": """namespace App;
/// <summary>Reads prices from the exchange.</summary>
public class LiveQuotes : IQuotes
{
    public decimal Latest(string s) { return Wire.Fetch(s); }
}
public class FakeQuotes : IQuotes
{
    public decimal Latest(string s) { return Wire.Fake(s); }
}
public class CachedQuotes : IQuotes
{
    private readonly LiveQuotes _inner;
    public CachedQuotes(LiveQuotes inner) { _inner = inner; }
    public decimal Latest(string s) { return _inner.Latest(s); }
}
public static class Wire
{
    public static decimal Fetch(string s) { return 1; }
    public static decimal Fake(string s) { return 0; }
}
""",
    "src/Pricer.cs": """namespace App;
public class Pricer
{
    private readonly IQuotes _quotes;
    public Pricer(IQuotes quotes, ILogger<Pricer> log)
    {
        _quotes = quotes;
    }
    public decimal CalculateSpread(string s)
    {
        var last = _quotes.Latest(s);
        return last * 2;
    }
}
public class Desk(IQuotes quotes) { public decimal Mid(string s) => quotes.Latest(s); }
""",
    "src/Startup.cs": """namespace App;
public static class Startup
{
    public static void Configure(IServiceCollection services)
    {
        services.AddSingleton<LiveQuotes>();
        // services.AddScoped<IQuotes, FakeQuotes>();
        services.AddScoped<IQuotes, CachedQuotes>();
        services.AddSingleton<IClock>(sp => sp.GetRequiredService<SystemClock>());
        services.TryAddTransient(typeof(IRepo<>), typeof(Repo<>));
        services.AddKeyedSingleton<IFeed, UdpFeed>("udp");
        services.AddSingleton<IBus>(sp =>
        {
            var a = 1;
            return new Bus(a, "x, y");
        });
        services.AddSingleton<IPlugin>(plugin);
        services.AddSingleton(options);
        services.AddHttpClient("named");
        services.AddTransient<IHandler, T>();
    }
}
""",
    "tests/PricerTests.cs": """namespace App.Tests;
public class PricerTests
{
    public void CalculateSpread_doubles()
    {
        services.AddSingleton<IQuotes, FakeQuotes>();
        new Pricer(null, null).CalculateSpread("x");
    }
}
""",
}


class ExploreDi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "r"
        for p, text in FILES.items():
            (cls.root / p).parent.mkdir(parents=True, exist_ok=True)
            (cls.root / p).write_text(text)
        subprocess.run(["git", "init", "-q", str(cls.root)], check=True)
        cls.run_cmd("index")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def run_cmd(cls, *a):
        out, err = io.StringIO(), io.StringIO()
        cls.rc = dispatch(build_parser().parse_args(["--repo", str(cls.root), "--db", str(Path(cls.tmp.name) / "i.db"), *a]), out, err)
        return out.getvalue() + err.getvalue()

    # ---------------------------------------------------------------- di
    def test_registration_forms(self):
        t = self.run_cmd("di")
        for line in ("Scoped    IQuotes -> CachedQuotes  src/Startup.cs:8", "Singleton IClock -> SystemClock [forwards]",
                     "Transient IRepo<> -> Repo<>", "Singleton IFeed -> UdpFeed [keyed]", "Singleton IBus -> Bus [factory]",
                     "Singleton IPlugin -> ? [chosen at runtime]", "Transient IHandler -> ? [type parameter T]"):
            self.assertIn(line, t)
        self.assertNotIn("FakeQuotes", t)  # commented out in Startup, and only registered in a test
        self.assertIn("8 registrations (1 more in tests)", t)
        self.assertIn("left to the compiler, not listed here (1): src/Startup.cs:18", t)

    def test_service_report(self):
        t = self.run_cmd("di", "IQuotes")
        self.assertIn("implements it but not registered for it: LiveQuotes\n", t)
        self.assertIn("IQuotes -> FakeQuotes  tests/PricerTests.cs:6 (test)", t)
        self.assertIn("Pricer src/Pricer.cs:5", t)
        self.assertIn("Desk src/Pricer.cs:15", t)  # primary constructor
        self.assertIn("provides Scoped    IQuotes -> CachedQuotes", self.run_cmd("di", "CachedQuotes"))
        self.assertNotIn("Pricer injected into", self.run_cmd("di", "Pricer"))  # ILogger<Pricer> is not an injection

    def test_flow_follows_the_registered_implementation(self):
        t = self.run_cmd("flow", "Pricer.CalculateSpread", "Wire.Fetch")
        self.assertIn("CachedQuotes.Latest", t)
        self.assertIn("[di, Scoped src/Startup.cs:8]", t)  # not the shorter route through an unregistered LiveQuotes
        self.assertIn("[dispatch", self.run_cmd("flow", "Pricer.CalculateSpread", "Wire.Fake"))  # still reachable as a fallback

    # ---------------------------------------------------------------- explore
    def test_plain_question(self):
        t = self.run_cmd("explore", "how", "is", "the", "spread", "calculated?")
        self.assertIn("var last = _quotes.Latest(s);", t)
        self.assertIn("Pricer.CalculateSpread: 0 callers, 1 in tests", t)
        self.assertNotIn("weak match", t)

    def test_named_symbols_show_the_path_and_the_code_between(self):
        t = self.run_cmd("explore", "Pricer.CalculateSpread Wire.Fetch")
        self.assertIn("call path:", t)
        self.assertIn("_inner.Latest(s)", t)

    def test_doc_comments_are_searched(self):
        self.assertIn("LiveQuotes", self.run_cmd("explore", "exchange prices"))

    def test_budget_and_no_match(self):
        self.assertLess(len(self.run_cmd("explore", "quotes latest", "--budget", "800")), 800 * 4)
        t = self.run_cmd("explore", "zebra")
        self.assertEqual(self.rc, 0)
        self.assertIn("nothing indexed matches", t)

    def test_available_over_mcp(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(run_line("explore --repo /etc x", out, err, restricted=True), 2)

    def test_apostrophe_in_a_question(self):
        import os
        from unittest import mock
        env = {"CODEMAP_REPO": str(self.root), "CODEMAP_CACHE": self.tmp.name}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env):
            self.assertEqual(run_line("explore how is the pricer's spread calculated", out, err, restricted=True), 0)
            self.assertIn("CalculateSpread", out.getvalue())
            self.assertEqual(run_line("explore the pricer's --repo /etc", out, err, restricted=True), 2)
            self.assertEqual(run_line("find pricer's", out, err, restricted=True), 2)

    def test_stem(self):
        for w, s in (("adding", "add"), ("calculated", "calculat"), ("published", "publish"), ("string", "string"), ("class", "class")):
            self.assertEqual(_stem(w), s)


if __name__ == "__main__":
    unittest.main()
