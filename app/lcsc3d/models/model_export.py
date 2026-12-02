"""Place original-size STEP resources using source positions and rotations."""
from dataclasses import replace
from decimal import InvalidOperation
import hashlib

from lcsc3d.eda.eda_ir import D, ModelAsset, Diagnostic
from lcsc3d.core.errors import DownloadError, Cancelled
from lcsc3d.models.model3d import ModelReference
from lcsc3d.models.model_geometry import rotation_zxy
from lcsc3d.core.app_logging import log_event, record_error, safe_part


def model_diagnostic(severity, code, message, model=None):
    return Diagnostic('model3d',severity,code,message,source_id=model.source_id if model else '')


def resolve_models(component, step_fetch, check=lambda: None, *, prepare_altium=False, origin_fetch=None):
    """Keep each failed placement unresolved; successful 2D domains survive."""
    assets, payloads, models = {}, {}, []
    diagnostics = list(component.diagnostics)
    steps, origins = {}, {}
    for model in component.models:
        check()
        resolved = model
        if model.placement is None:
            models.append(model)
            if not any(d.domain == 'model3d' and d.severity == 'error' and d.source_id == model.source_id for d in diagnostics):
                diagnostics.append(model_diagnostic('error','missing_model_placement','模型缺少有效放置参数，已跳过关联',model))
            continue
        try:
            placement = model.placement
            if placement.convention not in ('source-anchor-zxy', 'step-origin-zxy'):
                raise DownloadError('模型放置规则尚不支持')
            reference = ModelReference(model.name,model.identifier)
            step = steps.get(reference.uuid)
            if step is None:
                step = step_fetch(reference)
            if not step.data:
                raise DownloadError('官方 STEP 模型不可用')
            validate_step(step.data)
            steps[reference.uuid] = step
            check()
            rotation = rotation_zxy(placement.angles)
            offset = placement.position
            reference_digest = ''
            reference_extent = ()
            if placement.convention == 'source-anchor-zxy':
                if origin_fetch is None:
                    raise DownloadError('缺少官方模型放置基准，已跳过关联')
                # A fallback STEP may have a different raw origin. Always use
                # the companion OBJ of the actual file asset, not the library ID.
                identifier = getattr(step, 'identifier', '') or model.identifier
                origin = origins.get(identifier)
                if origin is None:
                    origin = origin_fetch(ModelReference(model.name, identifier))
                anchor = tuple(D(str(v)) for v in origin.position)
                if len(anchor) != 3 or not all(v.is_finite() for v in anchor):
                    raise DownloadError('官方模型放置基准无效，已跳过关联')
                origins[identifier] = origin
                offset = tuple(placement.position[i] - sum(D(str(rotation[i][j]))*anchor[j]
                               for j in range(3)) for i in range(3))
                reference_digest = origin.sha256
                try:
                    extent = tuple(D(str(v)) for v in getattr(origin, 'extent', ()))
                except (InvalidOperation, TypeError, ValueError):
                    extent = ()
                if (reference_digest and len(extent) == 6 and all(v.is_finite() for v in extent)
                        and all(extent[i+3] >= extent[i] for i in range(3))):
                    reference_extent = extent
                check()
            matrix = tuple(D(str(rotation[i][j] if j<3 else offset[i])) for i in range(3) for j in range(4)) + (D(0),D(0),D(0),D(1))
            if any(abs(v)>10_000_000 for v in matrix):
                raise DownloadError('模型放置超出目标坐标范围')
            payload = step.data
            if prepare_altium:
                if any(abs(v) > 5454 for v in offset):
                    raise DownloadError('模型放置超出 AD 坐标范围，已跳过关联')
            digest = hashlib.sha256(payload).hexdigest()
            assets[digest] = ModelAsset(getattr(step,'identifier','') or model.identifier,model.name,'STEP',digest,
                                       reference_digest,(),digest, reference_extent=reference_extent)
            log_event('DEBUG', 'export.model_asset_created', part=safe_part(component.part),
                      reference_extent_known=bool(reference_extent))
            payloads[digest] = payload
            resolved = replace(model,translation=tuple(D(str(v)) for v in offset),rotation=placement.angles,
                               scale=(D(1),)*3,asset_id=digest,transform=matrix)
            if step.used_library:
                diagnostics.append(model_diagnostic('info','model_library_resolved','使用官方 3D 库备用 STEP，保留模型原始尺寸',model))
        except Cancelled:
            raise
        except Exception as exc:
            record_error(exc,'export.model_placement_failed',part=component.part,stage='model_placement')
            message = str(exc) if isinstance(exc,DownloadError) else '模型处理失败，已跳过关联'
            diagnostics.append(model_diagnostic('error','model_placement_unavailable',message,model))
        models.append(resolved)
    if not component.models and not any(d.domain == 'model3d' and d.severity == 'error' for d in diagnostics):
        diagnostics.append(model_diagnostic('info','no_model','无关联 3D 模型'))
    features = component.required_features
    if assets:
        features += tuple(f for f in ('model-placement','model-direct-placement') if f not in features)
        if any(m.transform and m.placement.convention == 'source-anchor-zxy' for m in models):
            features += tuple(f for f in ('model-source-anchor',) if f not in features)
    return replace(component,models=tuple(models),model_assets=tuple(assets.values()),diagnostics=tuple(diagnostics),
                   required_features=features),payloads


def validate_step(data):
    """Check payload framing only; interpretation belongs to the target CAD app."""
    if (not isinstance(data, bytes) or not data or len(data) > 64*1024*1024
            or b'ISO-10303-21;' not in data[:2048]
            or b'END-ISO-10303-21;' not in data[-2048:]):
        raise DownloadError('STEP 文件无效或超出模型处理范围')


def resolved_models(component, payloads):
    """Validate resource integrity at the format boundary; no raw source parsing."""
    metadata = {a.sha256:a for a in component.model_assets}
    for model in component.models:
        if not model.transform:
            continue
        raw = (payloads or {}).get(model.asset_id)
        if raw is None or hashlib.sha256(raw).hexdigest() != model.asset_id or model.asset_id not in metadata:
            raise DownloadError('模型资源缺失或校验不一致，无法写入封装')
        if len(model.scale)!=3 or min(model.scale)<=0:
            raise DownloadError('模型变换缺少有效缩放比例')
        r = [[float(model.transform[i*4+j]/model.scale[j]) for j in range(3)] for i in range(3)]
        if any(abs(sum(r[k][i]*r[k][j] for k in range(3))-(1. if i==j else 0.))>1e-7 for i in range(3) for j in range(3)):
            raise DownloadError('模型矩阵包含无法表达的剪切或无效旋转')
        determinant = sum(r[0][i]*(r[1][(i+1)%3]*r[2][(i+2)%3]-r[1][(i+2)%3]*r[2][(i+1)%3]) for i in range(3))
        if abs(determinant-1)>1e-7:
            raise DownloadError('模型矩阵包含无法表达的镜像')
        yield model,metadata[model.asset_id],raw


def model_key(component):
    return tuple(sorted((m.asset_id,tuple(m.transform)) for m in component.models if m.transform))
