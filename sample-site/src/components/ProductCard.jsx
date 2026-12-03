import { Link } from 'react-router-dom'

// KNOWN ISSUES: product image has no alt text; meta text uses the low-contrast token;
// the "Add" button uses the low-contrast brand colour.
export default function ProductCard({ product }) {
  return (
    <div className="card">
      <Link to={`/products/${product.id}`}>
        <img src={product.image} />
      </Link>
      <div className="card-body">
        <div><b>{product.name}</b></div>
        <div className="card-meta">{product.category} · ${product.price}</div>
        <button className="btn" style={{ marginTop: 8 }}>Add</button>
      </div>
    </div>
  )
}
