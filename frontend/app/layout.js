import Link from 'next/link';
import TabBar, { Refresh } from './TabBar';
import './style.css';

export const metadata = { title: 'Sports Lab' };
export const viewport = { width: 'device-width', initialScale: 1, viewportFit: 'cover', themeColor: '#0a131d' };

export default function Layout({ children }) {
  return (
    <html lang="en">
      <body>
        <header>
          <Link className="brand" href="/plays">SPORTS <span>LAB</span></Link>
          <Refresh />
        </header>
        <main>{children}</main>
        <TabBar />
      </body>
    </html>
  );
}
