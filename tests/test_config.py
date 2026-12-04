from retcom.config import Settings


def test_cors_origins_split():
    s = Settings(_env_file=None, database_url="x", cors_origins=" http://a , ,http://b")
    assert s.cors_origins == ["http://a", "http://b"]


def test_cors_origins_default_empty():
    assert Settings(_env_file=None, database_url="x").cors_origins == []
