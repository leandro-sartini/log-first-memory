import unittest

from tests.helpers import TempHome
from log_first_memory import db, refs


class RefsTest(TempHome):
    def test_ref_roundtrip(self):
        self.assertEqual(refs.format_ref("4f2a9c1e-aaaa", 118), "s:4f2a9c1e#118")
        self.assertEqual(refs.parse_ref(refs.format_ref("4f2a9c1e-aaaa", 118)), ("4f2a9c1e", 118))
        self.assertEqual(refs.parse_ref("s:0a1b2c3d#4"), ("0a1b2c3d", 4))
        for bad in ("nope", "s:#3", "s:abc#", "s:abc#x"):
            with self.assertRaises(ValueError):
                refs.parse_ref(bad)

    def _conn_with(self, *ids):
        conn = db.connect()
        self.addCleanup(conn.close)
        for i in ids:
            conn.execute("INSERT INTO sessions(id) VALUES(?)", (i,))
        conn.commit()
        return conn

    def test_resolve_session(self):
        conn = self._conn_with("4f2a9c1e-aaaa", "9b00ffff-bbbb")
        self.assertEqual(refs.resolve_session(conn, "4f2a"), "4f2a9c1e-aaaa")
        with self.assertRaisesRegex(LookupError, "no session matches"):
            refs.resolve_session(conn, "zzzz")

    def test_resolve_session_accepts_s_prefix(self):
        conn = self._conn_with("4f2a9c1e-aaaa", "9b00ffff-bbbb")
        self.assertEqual(refs.resolve_session(conn, "s:4f2a9c1e"), "4f2a9c1e-aaaa")
        self.assertEqual(refs.resolve_session(conn, "s:9b00"), "9b00ffff-bbbb")

    def test_resolve_session_ambiguous(self):
        conn = self._conn_with("4f2a9c1e-aaaa", "4f2a9c1e-bbbb")
        with self.assertRaises(LookupError) as cm:
            refs.resolve_session(conn, "4f2a9c1e")
        self.assertIn("ambiguous", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
