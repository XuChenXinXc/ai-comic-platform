import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { api } from "../../api/client";
import { Input, Label, Select } from "../../components/ui";
import { fromTriState, toTriState } from "./helpers";

export function VisualBibleSection({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <section>
      <h4 className="mb-3 text-xs font-semibold uppercase tracking-wide text-muted">
        {title}
      </h4>
      <div className="grid gap-4 sm:grid-cols-2">{children}</div>
    </section>
  );
}

export function VisualBibleText({
  id,
  label,
  value,
  placeholder,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  placeholder?: string;
  onChange: (value: string) => void;
}) {
  return (
    <div>
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        value={value}
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
      />
    </div>
  );
}

export function VisualBibleTriState({
  id,
  label,
  value,
  onChange,
}: {
  id: string;
  label: string;
  value: boolean | null | undefined;
  onChange: (value: boolean | undefined) => void;
}) {
  return (
    <div>
      <Label htmlFor={id}>{label}</Label>
      <Select
        id={id}
        value={toTriState(value)}
        onChange={(event) => onChange(fromTriState(event.target.value))}
      >
        <option value="">未设置</option>
        <option value="false">禁用</option>
        <option value="true">启用</option>
      </Select>
    </div>
  );
}

export function VisualBibleNumber({
  id,
  label,
  value,
  onChange,
}: {
  id: string;
  label: string;
  value: number | null | undefined;
  onChange: (value: number | undefined) => void;
}) {
  const [text, setText] = useState(() =>
    value === null || value === undefined ? "" : String(value),
  );
  const focusedRef = useRef(false);
  useEffect(() => {
    if (!focusedRef.current) {
      setText(value === null || value === undefined ? "" : String(value));
    }
  }, [value]);
  return (
    <div>
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type="number"
        min={0}
        max={1}
        step={0.1}
        value={text}
        onFocus={() => {
          focusedRef.current = true;
        }}
        onBlur={() => {
          focusedRef.current = false;
          setText(value === null || value === undefined ? "" : String(value));
        }}
        onChange={(event) => {
          const raw = event.target.value;
          setText(raw);
          if (raw.trim() === "") {
            onChange(undefined);
            return;
          }
          const parsed = Number(raw);
          if (Number.isFinite(parsed)) {
            onChange(parsed);
          }
        }}
      />
    </div>
  );
}

/** 自动推导模式下的只读回显：展示最终会编译进提示词的规范原文。 */
export function VisualBibleDerivedPreview({ projectId }: { projectId: string }) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ["projects", projectId, "visual-bible-preview"],
    queryFn: () => api.projects.visualBiblePreview(projectId),
    enabled: Boolean(projectId),
    staleTime: 30_000,
  });
  if (isLoading) {
    return (
      <div className="rounded-xl border border-line px-3 py-2.5 text-xs leading-5 text-muted">
        正在推导当前画风的结构化约束…
      </div>
    );
  }
  if (isError || !data) {
    return (
      <div className="rounded-xl border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs leading-5 text-amber-800 dark:border-amber-500/25 dark:bg-amber-500/10 dark:text-amber-300">
        回显加载失败：无法获取当前画风的结构化推导结果，请刷新页面重试。
      </div>
    );
  }
  return (
    <div className="rounded-xl border border-sky-200 bg-sky-50 px-3 py-2.5 text-xs leading-5 text-sky-800 dark:border-sky-500/25 dark:bg-sky-500/10 dark:text-sky-300">
      <p className="mb-1 font-semibold">
        当前自动推导结果（依据「统一画风」，未保存也生效）
      </p>
      {!data.style_prompt?.trim() ? (
        <p>
          项目尚未保存统一画风：填写画风并点击「保存」后，这里会显示该画风自动推导出的结构化约束。
        </p>
      ) : data.rendered ? (
        <p>{data.rendered}</p>
      ) : (
        <p>
          当前画风未命中二维/水墨/写实/3D 类关键词，无结构化推导，仅使用画风原文。
        </p>
      )}
    </div>
  );
}
