import { NavLink, Route, Routes } from 'react-router-dom'
import { About } from './pages/About'
import { Coverage } from './pages/Coverage'
import { People } from './pages/People'
import { Person } from './pages/Person'
import { Ranks } from './pages/Ranks'
import { Search } from './pages/Search'

export function App() {
  return (
    <>
      <header>
        <nav>
          <NavLink to="/" end>
            Researchers
          </NavLink>
          <NavLink to="/papers">Papers</NavLink>
          <NavLink to="/coverage">Coverage</NavLink>
          <NavLink to="/ranks">CORE ranks</NavLink>
          <NavLink to="/about">About</NavLink>
        </nav>
      </header>
      <main>
        <Routes>
          <Route path="/" element={<People />} />
          <Route path="/people/:id" element={<Person />} />
          <Route path="/papers" element={<Search />} />
          <Route path="/coverage" element={<Coverage />} />
          <Route path="/ranks" element={<Ranks />} />
          <Route path="/about" element={<About />} />
          <Route path="*" element={<p className="status">No such page.</p>} />
        </Routes>
      </main>
    </>
  )
}
