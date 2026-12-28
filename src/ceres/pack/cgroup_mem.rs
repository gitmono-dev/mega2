use std::{
    fs,
    path::{Component, Path, PathBuf},
    sync::OnceLock,
};

use sysinfo::System;

pub(super) fn decode_memory(cache: &OnceLock<u64>, root: &Path) -> u64 {
    *cache.get_or_init(|| {
        let mut system = System::new();
        system.refresh_memory();
        capacity(system.total_memory(), root)
    })
}

#[derive(Clone, Copy, PartialEq)]
enum Hierarchy {
    Unified,
    Memory,
}

fn relative(path: &str) -> Option<&Path> {
    let path = Path::new(path.strip_prefix('/')?);
    path.components()
        .all(|c| matches!(c, Component::Normal(_)))
        .then_some(path)
}

// mountinfo escapes whitespace and backslashes, unlike /proc/self/cgroup.
fn mount_path(field: &str) -> Option<PathBuf> {
    let decoded = field
        .replace(r"\040", " ")
        .replace(r"\011", "\t")
        .replace(r"\012", "\n")
        .replace(r"\134", "\\");
    relative(&decoded).map(Path::to_owned)
}

fn mount(line: &str) -> Option<(Hierarchy, PathBuf, PathBuf)> {
    let (left, right) = line.split_once(" - ")?;
    let mut fields = right.split_ascii_whitespace();
    let fs = fields.next()?;
    let _source = fields.next()?;
    let options = fields.next()?;
    let hierarchy = match fs {
        "cgroup2" => Hierarchy::Unified,
        "cgroup" if options.split(',').any(|o| o == "memory") => Hierarchy::Memory,
        _ => return None,
    };
    let mut fields = left.split_ascii_whitespace();
    let root = mount_path(fields.nth(3)?)?;
    let point = mount_path(fields.next()?)?;
    fields.next()?;
    Some((hierarchy, root, point))
}

fn membership(line: &str) -> Option<(Hierarchy, &Path)> {
    let mut fields = line.splitn(3, ':');
    let hierarchy = match (fields.next()?, fields.next()?) {
        ("0", "") => Hierarchy::Unified,
        (id, controllers)
            if id.parse::<u32>().ok()? > 0 && controllers.split(',').any(|c| c == "memory") =>
        {
            Hierarchy::Memory
        }
        _ => return None,
    };
    Some((hierarchy, relative(fields.next()?)?))
}

fn finite_limit(path: &Path) -> Option<u64> {
    let value = fs::read_to_string(path).ok()?;
    let value = value.trim();
    if !value.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    value.parse::<u64>().ok().filter(|v| *v < (1 << 60))
}

fn capacity(host: u64, root: &Path) -> u64 {
    let (Ok(groups), Ok(mounts)) = (
        fs::read_to_string(root.join("proc/self/cgroup")),
        fs::read_to_string(root.join("proc/self/mountinfo")),
    ) else {
        return host;
    };
    let mut limit = host;
    for (hierarchy, leaf) in groups.lines().filter_map(membership) {
        let file = match hierarchy {
            Hierarchy::Unified => "memory.max",
            Hierarchy::Memory => "memory.limit_in_bytes",
        };
        for (kind, base, point) in mounts.lines().filter_map(mount) {
            if kind != hierarchy {
                continue;
            }
            let Ok(subtree) = leaf.strip_prefix(base) else {
                continue;
            };
            let mounted = root.join(point);
            // The empty ancestor is the mount itself. Never ascend past it.
            for node in subtree.ancestors() {
                if let Some(bytes) = finite_limit(&mounted.join(node).join(file)) {
                    limit = limit.min(bytes);
                }
            }
        }
    }
    limit
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn k8s_readiness_nested_ancestor_min() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        let effective = || capacity(8192, root);
        let write = |path: &str, value: &str| {
            let path = root.join(path);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, value).unwrap();
        };
        assert_eq!(effective(), 8192);
        let v2 = r"21 20 0:22 /team /sys/my\040group ro shared:1 - cgroup2 cgroup rw";
        let v1 = "24 20 0:24 / /v1 rw - cgroup cgroup rw,memory,hugetlb";
        write("proc/self/mountinfo", &format!("{v2}\n{v1}\n"));
        write("proc/self/cgroup", "0::/team/pod/child/app-1\n");
        write("sys/memory.max", "1");
        write("sys/my group/memory.max", "4096\n");
        write("sys/my group/pod/memory.max", "2048\n");
        write("sys/my group/pod/child/memory.max", "6144");
        write("sys/my group/pod/child/app-1/memory.max", "max\n");
        assert_eq!(effective(), 2048);
        assert_eq!(membership("0::/app:1").unwrap().1, Path::new("app:1"));
        let cache = OnceLock::new();
        assert_eq!(decode_memory(&cache, root), 2048);
        assert_eq!(capacity(1024, root), 1024);
        write("sys/my group/pod/child/app-1/memory.max", "512");
        assert_eq!(effective(), 512);
        assert_eq!(decode_memory(&cache, root), 2048);
        assert_eq!(decode_memory(&OnceLock::new(), root), 512);
        write("sys/my group/pod/child/app-1/memory.max", "max");
        write("sys/my group/pod/memory.max", "max");
        assert_eq!(effective(), 4096);
        write("sys/my group/memory.max", "max");
        write("sys/my group/pod/child/memory.max", "max");
        assert_eq!(effective(), 8192);

        write(
            "proc/self/cgroup",
            "2:cpu:/ignored\n4:hugetlb,memory:/a/b\n0::/team\n",
        );
        write("v1/a/b/memory.limit_in_bytes", "9223372036854771712");
        write("v1/a/memory.limit_in_bytes", "3072");
        write("v1/memory.limit_in_bytes", "4096");
        assert_eq!(effective(), 3072);
        write("v1/a/memory.limit_in_bytes", "1152921504606846976");
        assert_eq!(effective(), 4096);
        write("v1/memory.limit_in_bytes", "broken");
        assert_eq!(effective(), 8192);
        write("sys/my group/memory.max", "512");
        write("proc/self/cgroup", "0::/team\n");
        assert_eq!(effective(), 512);
        for bad in [
            "bogus",
            "0::relative",
            "0::/team/../x",
            "0::/team2",
            "3:notmemory:/a",
        ] {
            write("proc/self/cgroup", bad);
            assert_eq!(effective(), 8192);
        }
        write("proc/self/cgroup", "0::/team\n");
        write("proc/self/mountinfo", "malformed\n1 2 3 / - cgroup2");
        assert_eq!(effective(), 8192);
    }
}
