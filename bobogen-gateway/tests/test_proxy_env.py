"""proxy_env 单测：镜像主机名必须进入 NO_PROXY（R-42）。"""

from app.services.proxy_env import (
    add_no_proxy_hosts,
    apply_mirror_no_proxy,
    mirror_hostnames,
)


def test_mirror_hostnames_accepts_scheme_and_bare_domain():
    hosts = mirror_hostnames(
        "https://hf-mirror.com",
        "www.modelscope.cn",
    )
    assert hosts == ["hf-mirror.com", "www.modelscope.cn"]


def test_mirror_hostnames_skips_empty_and_invalid():
    assert mirror_hostnames(None, "") == []
    assert mirror_hostnames("   ", None) == []


def test_add_no_proxy_hosts_merges_and_dedupes():
    env = {"NO_PROXY": "localhost,127.0.0.1"}
    add_no_proxy_hosts(env, ["hf-mirror.com", "hf-mirror.com", "www.modelscope.cn"])
    assert env["NO_PROXY"] == "localhost,127.0.0.1,hf-mirror.com,www.modelscope.cn"
    # 两种大小写变量都写入，兼容 POSIX/Windows 客户端
    assert env["no_proxy"] == "localhost,127.0.0.1,hf-mirror.com,www.modelscope.cn"


def test_add_no_proxy_hosts_is_idempotent():
    env = {"NO_PROXY": "localhost,hf-mirror.com"}
    add_no_proxy_hosts(env, ["hf-mirror.com"])
    assert env["NO_PROXY"] == "localhost,hf-mirror.com"


def test_apply_mirror_no_proxy_reads_existing_env_endpoint():
    env = {
        "HF_ENDPOINT": "https://hf-mirror.com",
        "MODELSCOPE_DOMAIN": "www.modelscope.cn",
        "NO_PROXY": "localhost",
    }
    added = apply_mirror_no_proxy(env=env)
    assert "hf-mirror.com" in added
    assert "hf-mirror.com" in env["NO_PROXY"]
    assert "www.modelscope.cn" in env["NO_PROXY"]


def test_apply_mirror_no_proxy_ignores_disabled_config():
    env = {"NO_PROXY": "localhost"}
    added = apply_mirror_no_proxy(None, None, env=env)
    assert added == []
    assert env["NO_PROXY"] == "localhost"
