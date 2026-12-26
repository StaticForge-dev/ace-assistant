export function EmptyState({ title, hint }: { title: string; hint: string }) {
  return (
    <div className="ace-empty">
      <strong>{title}</strong>
      <span>{hint}</span>
    </div>
  );
}
