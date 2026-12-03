import { useParams, Link } from 'react-router-dom'
import { products } from '../data.js'

// KNOWN ISSUES: image without alt, quantity input without label, size chart image
// (informative content) without alt.
export default function ProductDetail() {
  const { id } = useParams()
  const product = products.find((p) => String(p.id) === id) || products[0]
  return (
    <>
      <p className="muted"><Link to="/products">Shop</Link> / {product.category}</p>
      <div style={{ display: 'flex', gap: 32, flexWrap: 'wrap' }}>
        <img src={product.image} width="420" />
        <div>
          <h1>{product.name}</h1>
          <p className="muted">${product.price} · Free returns within 30 days</p>
          <input type="number" defaultValue="1" style={{ width: 64 }} />{' '}
          <button className="btn">Add to cart</button>
          <h2>Size guide</h2>
          <img src="/img/size-chart.svg" />
        </div>
      </div>
    </>
  )
}
