import { Link } from 'react-router-dom'
import { posts } from '../data.js'

// KNOWN ISSUES: dates and "Read more" use the muted token; "Read more" links are ambiguous.
export default function Blog() {
  return (
    <>
      <h1>Journal</h1>
      {posts.map((post) => (
        <div key={post.slug} style={{ marginBottom: 24 }}>
          <h2>{post.title}</h2>
          <p className="muted">{post.date}</p>
          <p>{post.excerpt}</p>
          <Link className="muted" to={`/blog/${post.slug}`}>Read more</Link>
        </div>
      ))}
    </>
  )
}
