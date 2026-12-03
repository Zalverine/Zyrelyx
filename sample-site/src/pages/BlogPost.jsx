import { useParams } from 'react-router-dom'
import { posts } from '../data.js'

// KNOWN ISSUES: decorative image with no alt, heading skips to h5.
export default function BlogPost() {
  const { slug } = useParams()
  const post = posts.find((p) => p.slug === slug) || posts[0]
  return (
    <article>
      <h1>{post.title}</h1>
      <p className="muted">{post.date} · 4 min read</p>
      <img src="/img/team.svg" />
      <p>{post.excerpt} We wrote this guide after hearing the same question from customers every week.</p>
      <h5>What you will need</h5>
      <p>A gentle detergent, a drying rack and a little patience.</p>
    </article>
  )
}
