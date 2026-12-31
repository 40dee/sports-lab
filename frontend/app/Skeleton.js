export default function Skeleton({ label }) {
  return (
    <div role="status" aria-live="polite">
      <p className="subtitle"><span className="spinner" aria-hidden="true" /> {label}</p>
      <div className="skeleton tall" />
      <div className="skeleton" />
      <div className="skeleton" />
      <div className="skeleton" />
    </div>
  );
}
