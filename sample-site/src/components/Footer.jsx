import { Link } from 'react-router-dom'

// KNOWN ISSUES: low-contrast text, social links with no text.
export default function Footer() {
  return (
    <div className="footer">
      <div className="container">
        <p>© 2026 BrightCart. Prices include VAT where applicable.</p>
        <p>
          <Link to="/about">About</Link> · <Link to="/contact">Contact</Link> · <Link to="/help">Help</Link>
        </p>
        <div className="social">
          <a href="https://example.com/brightcart"><svg width="20" height="20"><rect width="20" height="20" fill="#999" /></svg></a>
          <a href="https://example.org/brightcart"><svg width="20" height="20"><circle cx="10" cy="10" r="10" fill="#999" /></svg></a>
        </div>
      </div>
    </div>
  )
}
