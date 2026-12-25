import type { ReactNode } from "react";

import { Button, Modal } from "./ui";

export interface ConfirmModalProps {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  description?: string;
  children?: ReactNode;
  confirmText?: string;
  cancelText?: string;
  confirmVariant?: "primary" | "danger";
  busy?: boolean;
}

/** 统一危险操作与不可逆操作的二次确认弹窗。 */
export function ConfirmModal({
  open,
  onClose,
  onConfirm,
  title,
  description,
  children,
  confirmText = "确认",
  cancelText = "取消",
  confirmVariant = "primary",
  busy = false,
}: ConfirmModalProps) {
  return (
    <Modal
      open={open}
      closable={!busy}
      onClose={() => {
        if (!busy) onClose();
      }}
      title={title}
      description={description}
      footer={
        <>
          <Button disabled={busy} onClick={onClose}>
            {cancelText}
          </Button>
          <Button variant={confirmVariant} busy={busy} onClick={onConfirm}>
            {confirmText}
          </Button>
        </>
      }
    >
      {children}
    </Modal>
  );
}
