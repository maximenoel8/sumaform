"""Static checks for the host-role compositions (#125). ansible is not installed here, so parse the YAML."""
import hashlib
import pathlib
import re

import jinja2
import yaml

A = pathlib.Path(__file__).parents[1]
ROOT = A.parent
COMMON = ["transactional", "base", "repos"]  # fixed head of every chain, see playbooks/site.yml
CONTAINERIZED = ["server_containerized", "proxy_containerized"]  # share containerized_common (#126)
KUBERNETES = ["server_kubernetes", "proxy_kubernetes"]  # share kubernetes_common (#127)
LONG_TAIL = ["mirror", "jenkins", "grafana", "registry", "locust", "salt_testenv", "virthost", "rhel_container",
             "dhcp_dns", "pxe_boot"] + KUBERNETES
PORTED = ["minion", "sshminion", "controller", "build_host"] + CONTAINERIZED + LONG_TAIL
# host roles whose playbook composes another host role of the same Terraform module (virthost hosts are minions too)
PLAYBOOK_ROLES = {"virthost": ["minion", "virthost"]}
SECRET_RE = re.compile(r"password|private_key|kubeconfig_content", re.I)


def load(p):
    return yaml.safe_load((A / p).read_text())


def walk(tasks):
    for t in tasks or []:
        yield t
        for k in ("block", "rescue", "always"):
            yield from walk(t.get(k))


def all_tasks():
    for f in sorted((A / "roles").glob("*/tasks/*.yml")):
        for t in walk(yaml.safe_load(f.read_text())):
            yield f, t


def chains():
    return load("host_roles.yml")["host_role_chains"]


def site_play():
    return load("playbooks/site.yml")[0]


def is_reboot(t):
    inc = t.get("ansible.builtin.include_role") or {}
    return inc.get("name") == "transactional" and inc.get("tasks_from") == "reboot"


def chain_for(roles):
    """Evaluate the real chain expressions of site.yml with jinja2 (extract shim = Ansible's)."""
    env = jinja2.Environment()
    env.filters["extract"] = lambda key, container, *more: container[key][more[0]] if more else container[key]
    env.filters["flatten"] = lambda lists: [x for l in lists for x in l]
    env.filters["unique"] = lambda seq: list(dict.fromkeys(seq))
    out = {}
    for phase in ("prepare", "configure", "install"):
        expr = site_play()["vars"][f"chain_{phase}"]
        hr = yaml.safe_load(env.from_string(site_play()["vars"]["_host_roles"]).render(roles=roles))
        out[phase] = env.from_string(expr).render(_host_roles=hr, host_role_chains=chains())
    return {k: yaml.safe_load(v) for k, v in out.items()}


def test_every_host_role_has_playbook_chain_and_ledger_row():
    ledger = {r["id"]: r for r in yaml.safe_load((A / "ledger/ledger.yml").read_text())["host_roles"]}
    for r in PORTED:
        pb = load(f"playbooks/{r}.yml")
        assert pb[0]["import_playbook"] == "site.yml" and pb[0]["vars"]["only_roles"] == PLAYBOOK_ROLES.get(r, [r])
        c = chains()[r]
        ordered = list(dict.fromkeys(c["prepare"] + c["configure"] + c["install"]))
        assert ledger[r]["roles"] == COMMON + ordered, r
        assert ledger[r]["playbook"] == f"{r}.yml"


def test_chain_roles_have_their_phase_files_and_no_client_host_role():
    for r, c in chains().items():
        for phase in ("prepare", "configure", "install"):
            for role in c[phase]:
                assert (A / "roles" / role / "tasks" / f"{phase}.yml").is_file(), (r, role, phase)
    assert "client" not in chains()  # no module, top.sls entry or salt/client at the pin


def test_ported_list_in_terraform_matches_playbooks():
    tf = (ROOT / "modules/host/main.tf").read_text()
    ported = re.search(r"ansible_ported_roles = \[(.*?)\]", tf).group(1)
    assert sorted(re.findall(r'"(\w+)"', ported)) == sorted(PORTED)
    files = sorted(p.stem for p in (A / "playbooks").glob("*.yml") if p.stem != "site")
    assert files == sorted(PORTED)


def test_site_has_phases_and_one_reboot_per_boundary():
    tasks = site_play()["tasks"]
    assert sum(is_reboot(t) for t in tasks) == 3
    idx = [i for i, t in enumerate(tasks) if "block" in t]
    assert len(idx) == 3  # prepare, configure, product install
    for i in idx:
        assert is_reboot(tasks[i + 1]), tasks[i]["name"]
    prepare, configure, install = (tasks[i]["block"] for i in idx)
    names = lambda b: [t["ansible.builtin.include_role"]["name"] for t in b]  # noqa: E731
    assert names(prepare)[:3] == ["base", "transactional", "repos"]
    assert names(configure)[0] == "base"
    # nothing reboots inside a phase block
    assert not any(is_reboot(t) for t in prepare + configure + install)
    # install is last, with its own reboot step after it, both behind the same condition
    assert tasks[idx[2]]["when"] == tasks[idx[2] + 1]["when"]


def product_install_runs(**host):
    env = jinja2.Environment()
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "1", "yes")
    tasks = site_play()["tasks"]
    expr = next(t for t in tasks if "block" in t and "install" in t["name"].lower())["when"]
    return env.from_string("{{ " + expr + " }}").render(**host) == "True"


def test_product_install_is_skipped_when_install_uyuni_via_testsuite_is_set():
    assert product_install_runs()
    assert product_install_runs(install_uyuni_via_testsuite=False)
    assert not product_install_runs(install_uyuni_via_testsuite=True)
    assert not product_install_runs(skip_server_install=True)  # Salt's own switch, same effect
    assert {r for r, c in chains().items() if c["install"]} == set(CONTAINERIZED)


def tasks_of(role):
    return [t for f in sorted((A / "roles" / role / "tasks").glob("*.yml"))
            for t in walk(yaml.safe_load(f.read_text()))]


def test_containerized_roles_share_common_role_without_duplicated_tasks():
    common = {t["name"] for t in tasks_of("containerized_common") if "name" in t}
    assert common
    server, proxy = ({t["name"] for t in tasks_of(r) if "name" in t} for r in CONTAINERIZED)
    assert not server & proxy  # no task tree repeated between the thin roles
    assert not (server | proxy) & common  # nor repeated from the shared role
    for r in CONTAINERIZED:
        assert chains()[r]["prepare"][0] == "containerized_common", r
        text = " ".join(str(t) for t in tasks_of(r))
        assert "write_config" in text and "authorize_peers" in text, r
    # non-containerized server and proxy are not ported: plan-time failure keeps working
    assert not (A / "playbooks" / "server.yml").exists() and not (A / "playbooks" / "proxy.yml").exists()


def test_terraform_ordering_server_proxy_client_is_untouched():
    tf = (ROOT / "modules/cucumber_testsuite/main.tf").read_text()
    assert "depends_on = [module.server_containerized]" in tf
    assert "ansible" not in tf  # no Ansible edits in the orchestration module


def test_libvirt_handoff_passes_peer_public_keys():
    assert "peer_public_keys" in (ROOT / "backend_modules/libvirt/host/main.tf").read_text()


def test_multi_role_chain_order_and_once():
    c = chain_for(["minion", "controller"])
    assert c["prepare"] == ["minion", "testsuite_pkgs", "controller_packages"]
    assert c["configure"][:2] == ["sshd_challenge_response", "minion"]
    assert c["configure"][2:] == chains()["controller"]["configure"]
    both = chain_for(["controller", "build_host", "sshminion"])
    for phase in both.values():
        assert len(phase) == len(set(phase)), phase  # shared roles run once
    assert both["configure"].count("ssh_keypair") == 1
    assert both["prepare"].index("controller_packages") < both["prepare"].index("testsuite_pkgs")


def test_controller_testsuite_before_https_service():
    c = chains()["controller"]["configure"]
    assert c.index("controller_testsuite") < c.index("controller_https")
    assert c.index("controller_ruby") < c.index("controller_testsuite")  # bundle install needs the symlinks


def test_no_copies_of_task_or_data_files():
    seen = {}
    for p in (A / "roles").rglob("*"):
        if p.is_file() and p.suffix in (".yml", ".j2", ".py", ".service", ".pem") or p.name == "run-testsuite":
            if "__pycache__" in p.parts or "filter_plugins" in p.parts:
                continue
            h = hashlib.sha256(p.read_bytes()).hexdigest()
            assert h not in seen, f"{p} is a copy of {seen[h]}"
            seen[h] = p


def test_every_package_install_branches_on_is_transactional():
    for f in (A / "roles").glob("*/tasks/*.yml"):
        s = f.read_text()
        if "ansible.builtin.package" in s or re.search(r"\b(zypper|dnf|yum|apt)\b.*install", s):
            assert "is_transactional" in s, f


def test_secret_tasks_are_masked():
    for f, t in all_tasks():
        text = str(t)
        src = (t.get("ansible.builtin.template") or {}).get("src")
        if src and (A / "roles" / f.parts[-3] / "templates" / src).is_file():  # loop items name the file at run time
            text += (A / "roles" / f.parts[-3] / "templates" / src).read_text()
        if SECRET_RE.search(text):
            assert t.get("no_log") is True, f"{f.relative_to(A)}: {t.get('name')}"


def test_run_host_is_one_combined_run():
    s = (A / "run_host.sh").read_text()
    assert "site.yml" in s and "for role in" not in s


def test_long_tail_host_roles_without_salt_state_have_an_empty_chain():
    # dhcp_dns and pxe_boot are Terraform-driven (provision = false) and have no Salt state at the pin
    for r in ("dhcp_dns", "pxe_boot"):
        assert chains()[r] == {"prepare": [], "configure": [], "install": []}
        assert not (ROOT / "salt" / r).exists()
        assert "roles:" + r not in (ROOT / "salt/top.sls").read_text()


def test_every_salt_top_entry_has_a_chain():
    top = (ROOT / "salt/top.sls").read_text()
    for r in re.findall(r"'roles:(\w+)'", top):
        assert r in chains(), r


def test_kubernetes_roles_share_common_role_and_containerized_tasks():
    common = {t["name"] for t in tasks_of("kubernetes_common") if "name" in t}
    assert common
    server, proxy = ({t["name"] for t in tasks_of(r) if "name" in t} for r in KUBERNETES)
    assert not server & proxy and not (server | proxy) & common
    for r in KUBERNETES:
        assert chains()[r]["prepare"] == ["kubernetes_common"]
        assert chains()[r]["configure"][0] == "kubernetes_common"
        text = " ".join(str(t) for t in tasks_of(r))
        assert "authorize_peers" in text and "ssh_keypair" in text, r  # no committed keys, peers from Terraform
    assert "write_config" in " ".join(str(t) for t in tasks_of("server_kubernetes"))  # SCC secrets, 0600


def test_mirror_and_jenkins_share_the_data_disk_tasks():
    for r in ("mirror", "jenkins"):
        text = " ".join(str(t) for t in tasks_of(r))
        assert "data_disk" in text and "parted" not in text.replace("'parted'", "").replace("parted,", ""), r
    assert any("parted" in str(t) for t in tasks_of("data_disk"))



def test_site_fails_early_without_keypair_and_points_to_smoke_todo():
    text = (A / "playbooks" / "site.yml").read_text()
    first = text.split("tasks:", 1)[1].split("- name: Phase prepare")[0]
    assert "ssh_private_key" in first and "ssh_public_key" in first and "SMOKE_TODO.md" in first
    for role in ("controller", "build_host", "proxy_containerized", "server_kubernetes", "proxy_kubernetes"):
        assert role in text.split("keypair_roles:", 1)[1].split("\n", 1)[0]


def test_libvirt_runs_script_relative_to_module_not_deployment():
    tf = (ROOT / "backend_modules/libvirt/host/main.tf").read_text()
    assert "${path.root}/ansible/" not in tf and "${path.module}/../../../ansible" in tf
    assert (ROOT / "backend_modules/libvirt/host/../../../ansible/run_host.sh").exists()


def test_ansible_first_boot_installs_guest_agent_on_non_suse_images():
    tf = (ROOT / "backend_modules/libvirt/host/main.tf").read_text()
    ud = (ROOT / "backend_modules/libvirt/host/user_data_ansible.yaml").read_text()
    assert "install_guest_agent" in tf and "qemu-guest-agent" in ud and "package_update: ${install_guest_agent}" in ud
    # Salt's first boot installs the agent on exactly these images, so the Ansible one must too
    salt = (ROOT / "backend_modules/libvirt/host/user_data.yaml").read_text()
    assert "qemu-guest-agent" in salt.split('image == "ubuntu2404o"', 1)[1]


def test_repos_role_avoids_dict_method_names_and_creates_config_dirs():
    t = (A / "roles" / "repos" / "tasks" / "main.yml").read_text()
    assert "repos_plan_result.keys" not in t and "repos_plan_result.certs[0].update" not in t  # dict methods
    assert t.index("Directories of the config files") < t.index("- name: Config files")


def test_non_suse_first_boot_allows_root_password_login():
    ud = (ROOT / "backend_modules/libvirt/host/user_data_ansible.yaml").read_text()
    assert "00-sumaform.conf" in ud and "PermitRootLogin yes" in ud


def test_apt_hosts_refresh_metadata_after_the_repos_are_written():
    cat = (A / "catalog" / "repos.yml").read_text()
    assert "refresh_repos_apt" in cat and "apt-get -yq update" in cat
    ud = (ROOT / "backend_modules/libvirt/host/user_data_ansible.yaml").read_text()
    assert ud.count("00-sumaform.conf") == 1 and "%{ if install_guest_agent ~}\n# 00-" not in ud  # ssh drop-in is for every image


def test_every_host_authorizes_the_deployment_key_in_base_prepare():
    t = (A / "roles" / "base" / "tasks" / "prepare.yml").read_text()
    assert "peer_public_keys" in t and t.index("peer_public_keys") < t.index("- name: Gather facts")


def test_templates_ported_from_salt_keep_salts_newline_handling():
    # Ansible trims the newline after a block tag by default, Salt does not: bashrc.j2 rendered
    # export MINION="x"export BUILD_HOST="y" on one line (sanity check: getaddrinfo failed)
    bad = [str(p) for p in (A / "roles").glob("*/templates/*.j2") if not p.read_text().startswith("#jinja2: trim_blocks: False\n")]
    assert not bad, bad


def test_zypper_installs_take_recommends_like_salt():
    t = (A / "roles" / "packages" / "tasks" / "install.yml").read_text()
    assert "community.general.zypper" in t and "disable_recommends: false" in t


def test_base_ports_salt_time_sls_ntp_and_chrony():
    t = (A / "roles" / "base" / "tasks" / "configure.yml").read_text()
    assert "use_ntp" in t and "ntpd" in t and "chronyd" in t
    for f in ("ntp.conf", "chrony.conf"):
        assert (A / "roles" / "base" / "files" / f).read_bytes() == (ROOT / "salt" / "default" / f).read_bytes()


def test_base_ports_salt_avahi_state():
    c = (A / "roles" / "base" / "tasks" / "configure.yml").read_text()
    t = (A / "roles" / "base" / "tasks" / "avahi.yml").read_text()
    assert "avahi.yml" in c and "avahi-daemon" in t and "mdns4" in t and "use-ipv6=no" in t
    assert (A / "roles" / "base" / "files" / "set_ip_in_etc_hosts.py").read_bytes() == (ROOT / "salt" / "default" / "set_ip_in_etc_hosts.py").read_bytes()


def test_hosts_without_the_minion_role_still_get_the_salt_minion_package():
    t = (A / "roles" / "base" / "tasks" / "configure.yml").read_text()
    assert "venv-salt-minion" in t and "'minion' not in roles" in t
    fw = next(l for l in t.splitlines() if "SuSEfirewall2" in l and "loop:" in l)
    assert "ufw" not in fw.split("#")[0]


def test_base_ports_salt_post_provisioning_cleanup():
    t = (A / "roles" / "base" / "tasks" / "configure.yml").read_text()
    s = (ROOT / "salt" / "post_provisioning_cleanup.sh").read_text()
    assert "remove salt-minion" in s and "purge salt-common" in s
    for pkg in ("salt-minion", "python3-salt", "python2-salt", "salt-common"):
        assert pkg in t


def test_run_host_keeps_a_copy_of_the_ansible_output():
    t = (A / "run_host.sh").read_text()
    assert "pipefail" in t and "tee" in t and "ansible-logs" in t


def test_second_apply_noise_is_not_reported_as_change():
    r = A / "roles"
    assert "skipped, since" in (r / "repos" / "tasks" / "commands.yml").read_text()
    assert "changed_when: false  # a scratch dir" in (r / "server_containerized" / "tasks" / "rhn_conf.yml").read_text()
    assert "UNCHANGED" in (r / "server_containerized" / "tasks" / "rhn.yml").read_text()


def test_server_restarts_only_when_a_config_changed():
    d = (A / "roles" / "server_containerized" / "tasks")
    ld, ts = (d / "large_deployment.yml").read_text(), (d / "testsuite.yml").read_text()
    assert "_ld_rhn_changed" in ld and "_tomcat_tune is changed" in ld and "_pg_tune is changed" in ld
    assert "when: _cobbler is changed" in ts and "changed_when: true" not in ld


def test_second_apply_leaves_the_salt_package_repo_and_static_units_alone():
    m = (A / "roles" / "repos" / "tasks" / "main.yml").read_text()
    assert "rpm -q" in m and "rejectattr('name', 'equalto', 'salt_bundle_repo')" in m
    assert "item.endswith('.timer')" in m


def test_ruby_links_are_made_again_after_the_gems():
    t = (A / "roles" / "controller_testsuite" / "tasks" / "configure.yml").read_text()
    assert "tasks_from: configure" in t and "_bundle is changed" in t
