// Placeholder for screens that still live in Streamlit. The address is configured, not committed.
export default function Soon({ title, includes }) {
  const streamlit = process.env.STREAMLIT_URL?.trim();
  return (
    <>
      <h1>{title}</h1>
      <div className="card">
        <p>This screen is coming in a later update.</p>
        <p className="subtitle">Until then, use the Streamlit app for {includes}.</p>
        {streamlit && <a href={streamlit} rel="noreferrer">Open Streamlit</a>}
      </div>
    </>
  );
}
