import ProductCard from '../components/ProductCard.jsx'
import { products } from '../data.js'

// KNOWN ISSUE: sort select has no label.
export default function Products() {
  return (
    <>
      <h1>Shop</h1>
      <p className="muted">{products.length} products</p>
      <select style={{ marginBottom: 16 }}>
        <option>Featured</option>
        <option>Price: low to high</option>
        <option>Price: high to low</option>
      </select>
      <div className="grid">
        {products.map((p) => <ProductCard key={p.id} product={p} />)}
      </div>
    </>
  )
}
