import { Link } from 'react-router-dom'
import ProductCard from '../components/ProductCard.jsx'
import { products } from '../data.js'

// KNOWN ISSUES: hero image without alt; heading levels skip from h1 to h4.
export default function Home() {
  return (
    <>
      <div className="hero">
        <img src="/img/hero.svg" />
        <div className="hero-text">
          <h1>Everyday goods, made well</h1>
          <Link className="btn" to="/products">Shop the collection</Link>
        </div>
      </div>
      <h4>Bestsellers</h4>
      <p className="muted">Our most-loved pieces this season.</p>
      <div className="grid">
        {products.slice(0, 3).map((p) => <ProductCard key={p.id} product={p} />)}
      </div>
    </>
  )
}
