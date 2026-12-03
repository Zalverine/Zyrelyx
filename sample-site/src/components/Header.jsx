import { useState } from 'react'
import { Link } from 'react-router-dom'

// KNOWN ISSUES: icon-only buttons with no accessible name; nav uses the low-contrast muted token.
export default function Header() {
  const [open, setOpen] = useState(false)
  return (
    <div className="header">
      <div className="container">
        <Link className="logo" to="/">BrightCart</Link>
        <div className="nav">
          <Link to="/products">Shop</Link>
          <Link to="/blog">Journal</Link>
          <Link to="/pricing">Membership</Link>
          <Link to="/about">About</Link>
        </div>
        <div>
          <button className="icon-btn"><svg width="16" height="16" viewBox="0 0 16 16"><circle cx="7" cy="7" r="5" stroke="#333" fill="none" /></svg></button>{' '}
          <button className="icon-btn" aria-expanded={open} onClick={() => setOpen(!open)}>
            <svg width="16" height="16" viewBox="0 0 16 16"><path d="M2 4h12M2 8h12M2 12h12" stroke="#333" /></svg>
          </button>
          {open && (
            <div className="menu">
              <Link to="/account">Account</Link>
              <Link to="/contact">Contact</Link>
              <Link to="/help">Help</Link>
              <a href="/cart"><img src="/img/product-1.svg" width="24" height="16" /></a>
            </div>
          )}
        </div>
      </div>
    </div>
  )
}
