//! Staged local-directory `CF_HDROP` + `NativeFiles` fallback when Windows Cloud Files
//! (`cldapi.dll` / `cldflt.sys` / NTFS SyncRoot) is unavailable (e.g. stripped Windows Server 2019
//! images or ReFS cache volumes). Materializes files on demand into `%LOCALAPPDATA%\Oink\Cache\StagedFiles`
//! and sweeps completed batches older than 24 hours.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, SystemTime};

use crate::content::{
    self, ReaderGuard,
    linked::Descriptor,
    namespace::{Namespace, NativeFiles, StoredFile},
};
use crate::model::{ContentSize, FileNode, MAX_DISCOVERED_NODES, NodeId, NodeKind, Unavailable};
use crate::{FileContents, FileEntry, FileMetadata, cloud_files};

static FALLBACK_ROOT: OnceLock<PathBuf> = OnceLock::new();
static NEXT_BATCH_ID: AtomicU64 = AtomicU64::new(1);

pub(super) fn enable(root: PathBuf) {
    if FALLBACK_ROOT.set(root.clone()).is_ok() {
        let _ = fs::create_dir_all(&root);
        sweep_expired(&root);
    }
}

pub(super) fn root() -> Option<PathBuf> {
    FALLBACK_ROOT.get().cloned()
}

fn sweep_expired(root: &Path) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    let cutoff = Duration::from_secs(cloud_files::RETENTION_SECS);
    let now = SystemTime::now();
    for entry in entries.flatten() {
        let path = entry.path();
        if !path
            .file_name()
            .and_then(|n| n.to_str())
            .is_some_and(|n| n.starts_with("batch-"))
        {
            continue;
        }
        let expired = entry
            .metadata()
            .ok()
            .and_then(|m| m.modified().ok())
            .and_then(|t| now.duration_since(t).ok())
            .is_some_and(|age| age >= cutoff);
        if expired {
            let _ = fs::remove_dir_all(path);
        }
    }
}

struct StagedNode {
    path: PathBuf,
    size: u64,
    version: u64,
    modified_ms: Option<i64>,
}

struct Materialized {
    batch_dir: PathBuf,
    roots: Vec<PathBuf>,
    by_node: HashMap<NodeId, StagedNode>,
}

pub(super) struct StagedOffer {
    root: PathBuf,
    entries: Vec<FileEntry>,
    contents: Arc<dyn FileContents>,
    materialized: Mutex<Option<Arc<Materialized>>>,
    build_gate: Mutex<()>,
    cancelled: AtomicBool,
}

impl StagedOffer {
    pub(super) fn new(root: PathBuf, entries: Vec<FileEntry>, contents: Arc<dyn FileContents>) -> Arc<Self> {
        let offer = Arc::new(Self {
            root,
            entries,
            contents: contents.clone(),
            materialized: Mutex::new(None),
            build_gate: Mutex::new(()),
            cancelled: AtomicBool::new(false),
        });
        if let Some(ns) = contents.namespace() {
            let native: Arc<dyn NativeFiles> = offer.clone();
            let _ = ns.bind_native(Arc::downgrade(&native));
        }
        offer
    }

    pub(super) fn cancel(&self) {
        self.cancelled.store(true, Ordering::Release);
        if let Some(done) = self.materialized.lock().unwrap().take() {
            let _ = fs::remove_dir_all(&done.batch_dir);
        }
    }

    pub(super) fn hdrop(&self, outer_cancelled: &AtomicBool) -> io::Result<Vec<u8>> {
        if outer_cancelled.load(Ordering::Acquire) || self.cancelled.load(Ordering::Acquire) {
            return Err(super::unavailable());
        }
        let done = self.ensure_materialized()?;
        Ok(super::super::files::build_hdrop(&done.roots))
    }

    fn ensure_materialized(&self) -> io::Result<Arc<Materialized>> {
        if let Some(done) = self.materialized.lock().unwrap().clone() {
            return Ok(done);
        }
        let _serial = self.build_gate.lock().unwrap();
        if let Some(done) = self.materialized.lock().unwrap().clone() {
            return Ok(done);
        }
        if self.cancelled.load(Ordering::Acquire) {
            return Err(super::unavailable());
        }
        sweep_expired(&self.root);
        let id = NEXT_BATCH_ID.fetch_add(1, Ordering::Relaxed);
        let batch_dir = self.root.join(format!("batch-{}-{id}", std::process::id()));
        let files_dir = batch_dir.join("files");
        fs::create_dir_all(&files_dir)?;
        let built = if let Some(ns) = self.contents.namespace() {
            self.materialize_namespace(ns.as_ref(), &batch_dir, &files_dir)
        } else {
            self.materialize_flat(&batch_dir, &files_dir)
        };
        match built {
            Ok(done) => {
                let done = Arc::new(done);
                *self.materialized.lock().unwrap() = Some(done.clone());
                Ok(done)
            }
            Err(err) => {
                let _ = fs::remove_dir_all(&batch_dir);
                Err(err)
            }
        }
    }

    fn materialize_namespace(
        &self,
        ns: &dyn Namespace,
        batch_dir: &Path,
        files_dir: &Path,
    ) -> io::Result<Materialized> {
        ns.prepare()?;
        if ns.source_link().is_some_and(|d| d.provisional) {
            return Err(content::unavailable(Unavailable::Permission));
        }
        let mut roots = Vec::new();
        let mut by_node = HashMap::new();
        let mut total_nodes = 0usize;
        let mut names = crate::content::namespace::Names::new(crate::sync::files::TargetOs::Windows);
        for root_node in ns.roots() {
            let safe = sanitize_component(&names.entry(&root_node)?.path);
            let dest = files_dir.join(&safe);
            self.populate_node(ns, &root_node, &dest, 0, &mut total_nodes, &mut by_node)?;
            roots.push(dest);
        }
        if roots.is_empty() {
            return Err(content::unavailable(Unavailable::NoSuchItem));
        }
        Ok(Materialized {
            batch_dir: batch_dir.to_path_buf(),
            roots,
            by_node,
        })
    }

    fn populate_node(
        &self,
        ns: &dyn Namespace,
        node: &FileNode,
        dest: &Path,
        depth: usize,
        total_nodes: &mut usize,
        by_node: &mut HashMap<NodeId, StagedNode>,
    ) -> io::Result<()> {
        if self.cancelled.load(Ordering::Acquire) {
            return Err(super::unavailable());
        }
        if depth > 64 || *total_nodes >= MAX_DISCOVERED_NODES {
            return Err(content::unavailable(Unavailable::LimitExceeded));
        }
        *total_nodes += 1;
        match &node.kind {
            NodeKind::Directory => {
                fs::create_dir_all(dest)?;
                let mut cursor = None;
                let mut names = crate::content::namespace::Names::new(crate::sync::files::TargetOs::Windows);
                loop {
                    let page = ns.list(node.id, cursor)?;
                    for child in &page.entries {
                        if child.kind.symlink_target().is_some() {
                            continue;
                        }
                        let safe = sanitize_component(&names.entry(child)?.path);
                        let child_dest = dest.join(safe);
                        self.populate_node(ns, child, &child_dest, depth + 1, total_nodes, by_node)?;
                    }
                    cursor = page.next;
                    if cursor.is_none() {
                        break;
                    }
                }
                Ok(())
            }
            NodeKind::File => {
                let selected = ns.select(node.id)?;
                let ContentSize::Known(expected_size) = selected.size else {
                    return Err(content::unavailable(Unavailable::InvalidData));
                };
                if let Some(parent) = dest.parent() {
                    fs::create_dir_all(parent)?;
                }
                let mut reader = ns.open(node.id, selected.version, 0)?;
                let mut writer = File::create(dest)?;
                let written = self.copy_checked(&mut reader, &mut writer)?;
                writer.flush()?;
                if written != expected_size {
                    return Err(content::unavailable(Unavailable::InvalidData));
                }
                by_node.insert(
                    node.id,
                    StagedNode {
                        path: dest.to_path_buf(),
                        size: expected_size,
                        version: selected.version,
                        modified_ms: selected.modified_ms,
                    },
                );
                Ok(())
            }
            _ => Ok(()),
        }
    }

    fn materialize_flat(&self, batch_dir: &Path, files_dir: &Path) -> io::Result<Materialized> {
        let mut roots = Vec::new();
        let mut seen_roots = std::collections::HashSet::new();
        for (idx, entry) in self.entries.iter().enumerate() {
            if self.cancelled.load(Ordering::Acquire) {
                return Err(super::unavailable());
            }
            let components: Vec<String> = entry
                .path
                .split(['/', '\\'])
                .filter(|s| !s.is_empty())
                .map(sanitize_component)
                .collect();
            if components.is_empty() {
                continue;
            }
            let top = files_dir.join(&components[0]);
            if seen_roots.insert(components[0].to_lowercase()) {
                roots.push(top);
            }
            let mut dest = files_dir.to_path_buf();
            for comp in &components {
                dest.push(comp);
            }
            if entry.is_dir {
                fs::create_dir_all(&dest)?;
            } else {
                if let Some(parent) = dest.parent() {
                    fs::create_dir_all(parent)?;
                }
                let mut reader = self.contents.open(idx)?;
                let mut writer = File::create(&dest)?;
                self.copy_checked(&mut reader, &mut writer)?;
                writer.flush()?;
            }
        }
        if roots.is_empty() {
            return Err(content::unavailable(Unavailable::NoSuchItem));
        }
        Ok(Materialized {
            batch_dir: batch_dir.to_path_buf(),
            roots,
            by_node: HashMap::new(),
        })
    }

    fn copy_checked(&self, reader: &mut dyn Read, writer: &mut File) -> io::Result<u64> {
        let mut buf = vec![0u8; 64 * 1024];
        let mut total = 0u64;
        loop {
            if self.cancelled.load(Ordering::Acquire) {
                return Err(super::unavailable());
            }
            let n = reader.read(&mut buf)?;
            if n == 0 {
                return Ok(total);
            }
            writer.write_all(&buf[..n])?;
            total = total.saturating_add(n as u64);
        }
    }
}

fn sanitize_component(raw: &str) -> String {
    let leaf = raw.rsplit(['/', '\\']).next().unwrap_or(raw).trim();
    let cleaned: String = leaf
        .chars()
        .map(|c| {
            if matches!(c, '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*') || c.is_control() {
                '_'
            } else {
                c
            }
        })
        .collect();
    let trimmed = cleaned.trim_end_matches(['.', ' ']);
    if trimmed.is_empty() || trimmed == "." || trimmed == ".." {
        "file".to_string()
    } else {
        trimmed.to_string()
    }
}

impl NativeFiles for StagedOffer {
    fn persist_link(&self, descriptor: &Descriptor) -> io::Result<()> {
        descriptor.validate()?;
        if descriptor.provisional {
            return Err(content::unavailable(Unavailable::Permission));
        }
        Ok(())
    }

    fn open(&self, node: NodeId, offset: u64) -> io::Result<crate::FileReader> {
        let done = self.ensure_materialized()?;
        let item = done
            .by_node
            .get(&node)
            .ok_or_else(|| content::unavailable(Unavailable::NoSuchItem))?;
        let mut file = File::open(&item.path)?;
        file.seek(SeekFrom::Start(offset))?;
        Ok(Box::new(file))
    }

    fn metadata(&self, node: NodeId) -> io::Result<FileMetadata> {
        let done = self.ensure_materialized()?;
        let item = done
            .by_node
            .get(&node)
            .ok_or_else(|| content::unavailable(Unavailable::NoSuchItem))?;
        Ok(FileMetadata {
            size: item.size,
            modified_ms: item.modified_ms,
            exec_bits: None,
        })
    }

    fn download(
        &self,
        check: &ReaderGuard,
        progress: &(dyn Fn(u64, u64) + Send + Sync),
    ) -> io::Result<Vec<StoredFile>> {
        check()?;
        let done = self.ensure_materialized()?;
        check()?;
        let stored: Vec<StoredFile> = done
            .by_node
            .iter()
            .map(|(node, item)| StoredFile {
                node: *node,
                version: item.version,
                size: item.size,
            })
            .collect();
        progress(stored.iter().map(|f| f.size).sum(), stored.len() as u64);
        Ok(stored)
    }
}
