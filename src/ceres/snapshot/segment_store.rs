//! Single-record, independently reclaimable frame segments. Anonymous files
//! have no restart index. A crash drops the files along with the cache.
//! Integers are little-endian. Only the payload range gets a locator.

use std::{
    fs::File,
    io::{self, Read, Seek, Write},
    path::Path,
};

use mst2_codec::treeframe::DATA_MAX_WIRE;
use sha2::{Digest, Sha256};

use crate::jupiter::storage::storage_locator::{LocatorKind, LocatorState, StorageLocator};

const MAGIC: &[u8; 8] = b"MST2SEG\0";
const VERSION: u16 = 1;
const SEAL: &[u8; 8] = b"MST2SEAL";
const OFFSET: usize = 8 + 2 + 8 + 4 + 32;
pub(super) const OVERHEAD: usize = OFFSET + 32 + 8;

pub(super) struct Segment {
    file: File,
    locator: StorageLocator,
}

fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "invalid MST/2 frame segment")
}

impl Segment {
    pub(super) fn seal(dir: &Path, generation: u64, wire: &[u8]) -> io::Result<Self> {
        if generation == 0 || wire.is_empty() || wire.len() > DATA_MAX_WIRE {
            return Err(invalid());
        }
        let mut file = tempfile::tempfile_in(dir)?;
        let mut header = Vec::with_capacity(OFFSET);
        header.extend_from_slice(MAGIC);
        header.extend_from_slice(&VERSION.to_le_bytes());
        header.extend_from_slice(&generation.to_le_bytes());
        header.extend_from_slice(&(wire.len() as u32).to_le_bytes());
        header.extend_from_slice(&Sha256::digest(wire));
        let checksum = Sha256::new()
            .chain_update(&header)
            .chain_update(wire)
            .finalize();
        file.write_all(&header)?;
        file.write_all(wire)?;
        file.write_all(&checksum)?;
        file.write_all(SEAL)?;
        file.sync_all()?;
        let locator = StorageLocator {
            storage_domain: "mst2-frame".into(),
            backend_id: "anonymous-segment-v1".into(),
            key: generation.to_string(),
            kind: LocatorKind::Segment,
            offset: Some(OFFSET as u64),
            length: wire.len() as u64,
            generation,
            state: LocatorState::Verified,
        };
        let mut segment = Self { file, locator };
        // No locator escapes until readback validates the complete seal.
        segment.read(generation)?;
        Ok(segment)
    }

    pub(super) fn len(&self) -> usize {
        self.locator.length as usize
    }

    pub(super) fn read(&mut self, generation: u64) -> io::Result<Vec<u8>> {
        let locator = &self.locator;
        if locator.kind != LocatorKind::Segment
            || locator.generation != generation
            || locator.key != generation.to_string()
            || locator.storage_domain != "mst2-frame"
            || locator.backend_id != "anonymous-segment-v1"
            || locator.offset != Some(OFFSET as u64)
            || locator.length > DATA_MAX_WIRE as u64
        {
            return Err(invalid());
        }
        let range = locator
            .physical_range(0..locator.length)
            .map_err(|_| invalid())?;
        if self.file.metadata()?.len() != range.end + 40 {
            return Err(invalid());
        }
        self.file.rewind()?;
        let mut header = [0; OFFSET];
        self.file.read_exact(&mut header)?;
        if &header[..8] != MAGIC
            || header[8..10] != VERSION.to_le_bytes()
            || header[10..18] != generation.to_le_bytes()
            || header[18..22] != (locator.length as u32).to_le_bytes()
        {
            return Err(invalid());
        }
        let mut data = vec![0; locator.length as usize];
        self.file.read_exact(&mut data)?;
        let mut footer = [0; 40];
        self.file.read_exact(&mut footer)?;
        let checksum = Sha256::new()
            .chain_update(header)
            .chain_update(&data)
            .finalize();
        if &footer[32..] != SEAL
            || footer[..32] != checksum[..]
            || header[22..] != Sha256::digest(&data)[..]
        {
            return Err(invalid());
        }
        Ok(data)
    }

    #[cfg(test)]
    pub(super) fn truncate(&self, len: u64) {
        self.file.set_len(len).unwrap();
    }
}

#[cfg(test)]
mod tests {
    use std::io::SeekFrom;

    use super::*;

    #[test]
    fn no_truncated_or_unsealed_tail_is_readable_through_a_locator() {
        let dir = tempfile::tempdir().unwrap();
        let mut seg = Segment::seal(dir.path(), 7, b"abc").unwrap();
        assert_eq!(seg.read(7).unwrap(), b"abc");
        assert!(seg.read(8).is_err());
        seg.file.seek(SeekFrom::End(-1)).unwrap();
        seg.file.write_all(b"!").unwrap();
        assert!(seg.read(7).is_err());
        seg.file.seek(SeekFrom::End(-1)).unwrap();
        seg.file.write_all(b"L").unwrap();
        assert_eq!(seg.read(7).unwrap(), b"abc");
        for len in (0..(OVERHEAD + 3) as u64).rev() {
            seg.truncate(len);
            assert!(seg.read(7).is_err(), "accepted {len} bytes");
        }
    }

    #[test]
    fn bad_record_digest_rejected_even_with_a_valid_footer() {
        let dir = tempfile::tempdir().unwrap();
        let mut seg = Segment::seal(dir.path(), 11, b"data").unwrap();
        seg.file.rewind().unwrap();
        let mut bytes = Vec::new();
        seg.file.read_to_end(&mut bytes).unwrap();
        bytes[OFFSET - 1] ^= 1;
        let end = OFFSET + 4;
        let new_checksum = Sha256::digest(&bytes[..end]);
        bytes[end..end + 32].copy_from_slice(&new_checksum);
        seg.file.rewind().unwrap();
        seg.file.write_all(&bytes).unwrap();
        assert!(seg.read(11).is_err());
    }
}
