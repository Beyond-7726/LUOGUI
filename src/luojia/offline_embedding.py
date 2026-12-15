"""Explicit offline fastembed adapter for isolated validation, never downloads."""
from pathlib import Path
from hashlib import sha256
from luojia.build_vectors import EmbeddingSpace,canonical


class OfflineEmbedding:
    def __init__(self,snapshot,*,workspace_root):
        snapshot=Path(snapshot).resolve();root=Path(workspace_root).resolve()
        if not snapshot.is_relative_to(root/'.tmp'):raise ValueError('isolated_model_copy_required')
        files=sorted(p for p in snapshot.iterdir() if p.is_file())
        if not (snapshot/'model_optimized.onnx').is_file() or not (snapshot/'tokenizer.json').is_file():raise ValueError('offline_model_missing_no_cloud_fallback')
        hashes=[]
        for path in files:
            h=sha256()
            with path.open('rb') as f:
                while block:=f.read(1024*1024):h.update(block)
            hashes.append((path.name,h.hexdigest()))
        self.space=EmbeddingSpace('local','offline-onnx-cpu','BAAI/bge-small-zh-v1.5',512,
            'fastembed-default-v1',sha256(canonical(hashes).encode()).hexdigest())
        from fastembed import TextEmbedding
        self.model=TextEmbedding(model_name=self.space.model,specific_model_path=str(snapshot),
            cache_dir=str(snapshot.parent/'s4b-local-runtime'),local_files_only=True,threads=2,providers=['CPUExecutionProvider'])

    def __call__(self,texts):
        return [v.tolist() for v in self.model.embed(texts,batch_size=16)]
