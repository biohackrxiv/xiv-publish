# Regenerate the figures.  Graphviz is not in the tool's closure: it is a drawing
# tool, not something xiv-publish runs, so it is asked for explicitly.
#
#   make            both figures, both formats
#   make workflow.svg
DOT ?= dot

DOT_FILES = workflow.dot review.dot
SVG = $(DOT_FILES:.dot=.svg)
PNG = $(DOT_FILES:.dot=.png)

all: $(SVG) $(PNG)

%.svg: %.dot
	$(DOT) -Tsvg $< -o $@

%.png: %.dot
	$(DOT) -Tpng -Gdpi=130 $< -o $@

clean:
	rm -f $(SVG) $(PNG)

.PHONY: all clean
