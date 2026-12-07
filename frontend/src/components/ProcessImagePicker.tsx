import { useRef, useState, type ChangeEvent } from "react";

const acceptedImages = "image/jpeg,image/png,image/gif,image/webp";

type ImageDraftPreview = {
  localId: string;
  previewUrl: string;
  file?: Pick<File, "name">;
  status: "uploading" | "ready" | "error";
  error?: string;
};

export function ProcessImageInputs({
  onFiles, disabled, camera = false,
}: {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
  camera?: boolean;
}) {
  const files = useRef<HTMLInputElement>(null);
  const cameraInput = useRef<HTMLInputElement>(null);
  const handleChange = (event: ChangeEvent<HTMLInputElement>) => {
    const selected = Array.from(event.currentTarget.files ?? []);
    event.currentTarget.value = "";
    if (selected.length) onFiles(selected);
  };

  return (
    <div className="flex flex-wrap items-center gap-2">
      {camera && (
        <>
          <span className="hidden [@media(pointer:coarse)]:inline-flex">
            <button type="button" disabled={disabled} onClick={() => cameraInput.current?.click()} className="quiet-button text-xs">
              拍照
            </button>
          </span>
          <input ref={cameraInput} type="file" accept="image/*" capture="environment" disabled={disabled}
            tabIndex={-1} className="sr-only" aria-label="拍摄过程图" onChange={handleChange} />
        </>
      )}
      <button type="button" disabled={disabled} onClick={() => files.current?.click()}
        className="quiet-button text-xs" data-process-image-trigger>
        {camera ? "选照片" : "＋ 上传过程图"}
      </button>
      <input ref={files} type="file" accept={acceptedImages} multiple disabled={disabled}
        tabIndex={-1} className="sr-only" aria-label="选择过程图" onChange={handleChange} />
    </div>
  );
}

export function ImagePreviewModal({ src, alt, onClose }: { src: string; alt: string; onClose: () => void }) {
  return (
    <div role="dialog" aria-label="图片预览" className="image-preview-modal" onClick={onClose}>
      <div className="image-preview-dialog" onClick={(event) => event.stopPropagation()}>
        <img src={src} alt={alt} className="image-preview-full" />
        <button type="button" className="quiet-button image-preview-close" onClick={onClose}>关闭预览</button>
      </div>
    </div>
  );
}

export function ProcessImageDrafts({
  images, notice, busy, blocked, onRemove, onRetry,
}: {
  images: readonly ImageDraftPreview[];
  notice?: string | null;
  busy?: boolean;
  blocked?: boolean;
  onRemove: (localId: string) => void;
  onRetry?: (localId: string) => void;
}) {
  const [preview, setPreview] = useState<string | null>(null);
  return (
    <>
      {blocked && <p className="text-xs text-amber-800">今日图片解析额度已用完，仍可提交文字作答。</p>}
      {notice && !images.some(({ error }) => error === notice) && <p role="alert" className="text-xs text-rose-700">{notice}</p>}
      {images.length > 0 && (
        <div className="attachment-thumb-list">
          {images.map((image, index) => (
            <div className="draft-thumb-card" key={image.localId}>
              <button type="button" className="attachment-thumb-card" aria-label={`预览待提交过程图 ${index + 1}`}
                onClick={() => setPreview(image.previewUrl || null)}>
                {image.previewUrl && <img src={image.previewUrl} alt={image.file?.name || `过程图 ${index + 1}`}
                  className="attachment-thumb-img" />}
                <span className="attachment-thumb-tag">
                  {image.status === "uploading" ? "上传中…" : image.status === "error" ? "上传失败" : "过程图"}
                </span>
              </button>
              <button type="button" aria-label={`移除过程图 ${index + 1}`} className="draft-thumb-remove"
                disabled={busy} onClick={() => onRemove(image.localId)}>×</button>
              {image.status === "error" && (
                <div className="mt-1 flex items-center gap-1 text-xs text-rose-700">
                  <span>{image.error || "上传失败"}</span>
                  {onRetry && <button type="button" className="underline" disabled={busy}
                    onClick={() => onRetry(image.localId)}>重试</button>}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
      {preview && <ImagePreviewModal src={preview} alt="待提交过程图预览" onClose={() => setPreview(null)} />}
    </>
  );
}
