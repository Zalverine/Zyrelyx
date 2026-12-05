const base = [
  { name: 'Canvas Tote', category: 'Bags', price: 29 },
  { name: 'Linen Shirt', category: 'Clothing', price: 59 },
  { name: 'Ceramic Mug', category: 'Home', price: 18 },
  { name: 'Wool Beanie', category: 'Accessories', price: 24 },
  { name: 'Desk Lamp', category: 'Home', price: 79 },
  { name: 'Trail Bottle', category: 'Outdoors', price: 22 },
]

// Catalogue size is a build setting so the same site can be scanned at 6 or 300 products
// for the scaling benchmark: VITE_CATALOG_SIZE=200 npm run build
const size = Math.max(1, Number(import.meta.env.VITE_CATALOG_SIZE) || base.length)

export const products = Array.from({ length: size }, (_, i) => {
  const b = base[i % base.length]
  const series = Math.floor(i / base.length)
  return {
    id: i + 1,
    name: series ? `${b.name} No. ${series + 1}` : b.name,
    category: b.category,
    price: b.price + series,
    image: `/img/product-${(i % base.length) + 1}.svg`,
  }
})

export const posts = [
  { slug: 'caring-for-linen', title: 'Caring for linen', date: 'Nov 12, 2026', excerpt: 'Wash cold, dry flat, and skip the iron.' },
  { slug: 'packing-light', title: 'Packing light for a weekend', date: 'Oct 30, 2026', excerpt: 'Seven items, three outfits, one tote.' },
  { slug: 'studio-visit', title: 'A visit to our ceramics studio', date: 'Oct 2, 2026', excerpt: 'Where every mug is thrown by hand.' },
]
