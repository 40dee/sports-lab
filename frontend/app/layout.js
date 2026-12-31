import Link from 'next/link';
import './style.css';

export const metadata = { title: 'Sports Lab' };

export default function Layout({ children }) {
  return (
    <html lang="en">
      <body>
        <header>
          <Link className="brand" href="/plays">Sports Lab</Link>
          <nav aria-label="Main navigation">
            <Link href="/plays">Plays</Link>
            <Link href="/combos">Combos</Link>
            <Link href="/results">Results</Link>
          </nav>
        </header>
        <main>{children}</main>
      </body>
    </html>
  );
}
