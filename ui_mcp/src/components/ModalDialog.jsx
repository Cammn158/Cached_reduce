import { useEffect, useRef, useState } from "preact/hooks";
import { Icon } from "../icons.jsx";

export function ModalDialog({ open, title, subtitle, onClose, children, footer }) {
  const ref = useRef(null);

  useEffect(() => {
    const dlg = ref.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      try {
        dlg.showModal();
      } catch (_) {
        dlg.setAttribute("open", "");
      }
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  if (!open) return null;

  return (
    <dialog
      ref={ref}
      className="ks-dialog"
      onCancel={(e) => {
        e.preventDefault();
        onClose?.();
      }}
      onClick={(e) => {
        if (e.target === ref.current) onClose?.();
      }}
    >
      <div className="ks-dialog-box">
        <div className="ks-dialog-head">
          <div>
            <h3>{title}</h3>
            {subtitle && <p className="ks-muted ks-xs">{subtitle}</p>}
          </div>
          <button type="button" className="ks-icon-btn" onClick={onClose} aria-label="Đóng">
            <Icon name="X" size={16} />
          </button>
        </div>
        <div className="ks-dialog-body">{children}</div>
        {footer && <div className="ks-dialog-foot">{footer}</div>}
      </div>
    </dialog>
  );
}

export function InputDialog({ open, title, subtitle, label, placeholder, initialValue = "", confirmLabel = "Lưu", onConfirm, onClose }) {
  const [val, setVal] = useState(initialValue);
  useEffect(() => {
    if (open) setVal(initialValue || "");
  }, [open, initialValue]);

  const submit = (e) => {
    e?.preventDefault();
    onConfirm?.(val.trim());
  };

  return (
    <ModalDialog
      open={open}
      title={title}
      subtitle={subtitle}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="ks-btn ks-btn-ghost" onClick={onClose}>
            Hủy
          </button>
          <button type="button" className="ks-btn ks-btn-primary" onClick={submit}>
            {confirmLabel}
          </button>
        </>
      }
    >
      <form onSubmit={submit} className="ks-field">
        {label && <label>{label}</label>}
        <input
          type="text"
          className="ks-input"
          value={val}
          placeholder={placeholder}
          autoFocus
          onInput={(e) => setVal(e.currentTarget.value)}
        />
      </form>
    </ModalDialog>
  );
}

export function ConfirmDialog({ open, title, message, confirmLabel = "Xác nhận", danger = false, onConfirm, onClose }) {
  return (
    <ModalDialog
      open={open}
      title={title}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="ks-btn ks-btn-ghost" onClick={onClose}>
            Hủy
          </button>
          <button
            type="button"
            className={`ks-btn ${danger ? "ks-btn-danger" : "ks-btn-primary"}`}
            onClick={() => onConfirm?.()}
          >
            {confirmLabel}
          </button>
        </>
      }
    >
      <p className="ks-body-text">{message}</p>
    </ModalDialog>
  );
}
